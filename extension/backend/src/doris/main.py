"""DORIS Backend - Main application entry point."""

import asyncio
import logging
import os

from robyn import ALLOW_CORS, Robyn
from robyn.openapi import Contact, OpenAPI, OpenAPIInfo

from .config import settings
from .services.network import get_network_service
from .services.persistent_log import (
    setup_persistent_logging,
    start_dmesg_capture,
    start_power_capture,
)
from .routes import (
    register_arming_routes,
    register_artemis_routes,
    register_attitude_routes,
    register_blueos_routes,
    register_camera_routes,
    register_configuration_routes,
    register_dive_routes,
    register_frame_routes,
    register_log_routes,
    register_media_routes,
    register_mission_routes,
    register_network_routes,
    register_notification_routes,
    register_recorder_routes,
    register_sensor_routes,
    register_system_routes,
)
from .services import ip_camera_recorder
from .services.agt_serial import reconcile_agt_serial
from .services.camera_presets import apply_active_preset_best_effort
from .services.dive_processing import recover_interrupted_runs
from .services.dive_records import find_latest_active_dive_record
from .services.external_storage import start_external_storage_setup
from .services.frame import FrameService
from .services.hotspot_radio import setup_hotspot_radio
from .services.mdns import restart_avahi, setup_doris_local, start_hotspot_dns
from .services.safe_surface import safe_surface_service
from .services.storage import DATA_ROOT
from .services.timesync import timesync_service
from .services.usb_storage import start_usb_storage_probe
from .services.wifi_driver import setup_wifi_driver
from .utils import deploy_artemis_svl, deploy_lua_scripts, disable_usb_autosuspend, restart_firmware


AUTOPILOT_RESTART_DELAY_S = 10


POST_REBOOT_SETTLE_S = 8


POST_REBOOT_PARAM_RETRIES = 3
POST_REBOOT_PARAM_RETRY_DELAY_S = 5


async def _restart_autopilot(logger: logging.Logger) -> None:
    """Restart the autopilot once after boot, then apply post-reboot params.

    The Artemis sends GPS_INPUT over USB-serial, but if the autopilot
    initialises its GPS_MAV driver before the serial port is fully
    enumerated, the driver silently stops consuming GPS data.  A single
    deferred restart lets the driver re-probe the now-ready port.

    After the reboot the relay driver will have initialised (RELAY1_FUNCTION
    was set in the pre-reboot frame apply), so we can now assign the relay
    pin to channel 14 via RELAY1_PIN.
    """
    await asyncio.sleep(AUTOPILOT_RESTART_DELAY_S)
    try:
        await restart_firmware(logger)
        logger.info("Deferred autopilot restart complete (GPS serial re-init)")
    except Exception as e:
        logger.warning("Deferred autopilot restart failed (non-critical): %s", e)
        return

    await asyncio.sleep(POST_REBOOT_SETTLE_S)

    frame_service = FrameService()
    for attempt in range(1, POST_REBOOT_PARAM_RETRIES + 1):
        try:
            ok = await frame_service.apply_post_reboot_params()
            if ok:
                logger.info("Post-reboot relay params applied and verified (attempt %d)", attempt)
                return
            logger.warning(
                "Post-reboot params not verified (attempt %d/%d), retrying in %ds",
                attempt, POST_REBOOT_PARAM_RETRIES, POST_REBOOT_PARAM_RETRY_DELAY_S,
            )
        except Exception as e:
            logger.warning("Post-reboot param attempt %d failed: %s", attempt, e)
        await asyncio.sleep(POST_REBOOT_PARAM_RETRY_DELAY_S)

    logger.error("Post-reboot params failed after %d attempts", POST_REBOOT_PARAM_RETRIES)


def create_app() -> Robyn:
    """Create and configure the Robyn application."""

    setup_persistent_logging()

    # Create app with OpenAPI documentation
    app = Robyn(
        file_object=__file__,
        openapi=OpenAPI(
            info=OpenAPIInfo(
                title="DORIS API",
                description="Deep Ocean Research and Imaging System - BlueOS Extension API",
                version="0.1.0",
                contact=Contact(
                    name="Patrick José Pereira",
                    url="https://github.com/patrickelectric",
                    email="patrickelectric@gmail.com",
                ),
            ),
        ),
    )

    # Enable CORS for frontend
    ALLOW_CORS(app, origins=["*"])

    # Register BlueOS integration routes (must be first for /register_service)
    register_blueos_routes(app)

    # Lua-compatible recorder control (GET /rec/start, /rec/stop) — register before / static
    register_recorder_routes(app)

    # Register API routes
    register_system_routes(app)
    register_network_routes(app)
    register_sensor_routes(app)
    register_mission_routes(app)
    register_media_routes(app)
    register_configuration_routes(app)
    register_camera_routes(app)
    register_dive_routes(app)
    register_frame_routes(app)
    register_arming_routes(app)
    register_notification_routes(app)

    register_log_routes(app)

    # Register WebSocket routes
    register_attitude_routes(app)
    register_artemis_routes(app)

    logger = logging.getLogger(__name__)

    @app.startup_handler
    async def on_startup():
        disable_usb_autosuspend(logger)

        try:
            for dive_id in recover_interrupted_runs(DATA_ROOT / "dives"):
                logger.warning("Processing of %s was interrupted; marked failed", dive_id)
        except Exception as e:
            logger.warning("Interrupted-processing recovery skipped: %s", e)

        lua_deployed = deploy_lua_scripts(logger)
        deploy_artemis_svl(logger)

        if lua_deployed:
            await restart_firmware(logger)

        try:
            await setup_wifi_driver()
        except Exception as e:
            logger.warning("WiFi driver setup skipped: %s", e)

        try:
            await setup_hotspot_radio()
        except Exception as e:
            logger.warning("Hotspot radio setup skipped: %s", e)

        # Runs before the frame apply because writing the serial configuration
        # restarts the autopilot, which would cut a param sweep in half.
        try:
            dive_active = (
                find_latest_active_dive_record(DATA_ROOT / "dives") is not None
            )
            await reconcile_agt_serial(dive_in_progress=dive_active)
        except Exception as e:
            logger.warning("AGT serial port check skipped: %s", e)

        frame_service = FrameService()
        try:
            await frame_service.apply_frame_if_needed()
        except Exception as e:
            logger.warning("Frame setup skipped: %s", e)

        try:
            await setup_doris_local()
        except Exception as e:
            logger.warning("doris.local setup skipped: %s", e)

        network_service = get_network_service()
        hotspot_changed = False
        try:
            await network_service.configure_hotspot()
            hotspot_changed = True
        except Exception as e:
            logger.warning("Hotspot configuration skipped: %s", e)

        # Force the AP/STA intent back to AP and pre-emptively disconnect
        # any client association so a saved client WLAN can't quietly
        # auto-join behind our back. Power cycle == AP, always.
        try:
            await network_service.reset_wlan_to_ap_on_boot()
        except Exception as e:
            logger.warning("WLAN intent reset skipped: %s", e)

        try:
            await start_hotspot_dns()
        except Exception as e:
            logger.warning("Hotspot DNS skipped: %s", e)

        try:
            await restart_avahi(force=hotspot_changed)
        except Exception as e:
            logger.warning("Avahi restart skipped: %s", e)

        asyncio.get_event_loop().create_task(network_service.start_ap_watchdog())

        try:
            start_external_storage_setup()
        except Exception as e:
            logger.warning("External storage setup skipped: %s", e)

        try:
            start_usb_storage_probe()
        except Exception as e:
            logger.warning("USB storage probe skipped: %s", e)

        timesync_service.start_background_sync()
        safe_surface_service.start()
        start_dmesg_capture()
        start_power_capture()

        # Pre-warm GStreamer so the first dive recording doesn't pay the
        # one-time ~4 s Gst.init() plugin-registry scan at bottom
        # detection.  Run off the event loop (init blocks) and don't await
        # it -- startup shouldn't wait on it, and recording falls back to
        # lazy init if this hasn't finished yet.
        try:
            asyncio.get_event_loop().run_in_executor(None, ip_camera_recorder.prewarm)
        except Exception as e:
            logger.warning("GStreamer prewarm scheduling skipped: %s", e)

        # Re-apply the active camera preset once the camera/manager have had
        # time to come up.  Best-effort and off the critical path: a missing
        # camera or an uninstalled br4kcam-manager just logs and moves on.
        # The br4kcam-manager usually finishes booting after DORIS, so retry
        # with backoff instead of giving up after a single shot (otherwise the
        # active preset silently never applies on a cold boot).
        async def _apply_active_camera_preset() -> None:
            await asyncio.sleep(15)
            await apply_active_preset_best_effort(logger, retries=10)

        asyncio.get_event_loop().create_task(_apply_active_camera_preset())

        logger.info("DORIS backend startup complete")
        asyncio.get_event_loop().create_task(_restart_autopilot(logger))

    # ── Streaming roots for media downloads ─────────────────────────
    #
    # ``/api/v1/media/download?path=…`` issues a 302 to one of these
    # mounts, which are served by Robyn via ``actix_files::Files`` —
    # true async streaming with HTTP Range support and zero buffering on
    # the Pi. This is the only file path in Robyn 0.76 that doesn't
    # ``read_to_end`` the entire file before responding (FileResponse
    # does, which OOMs on multi-GB recordings).
    #
    # Each call to ``serve_directory`` is registered at startup; actix
    # resolves the on-disk path at request time, so files appearing on
    # the USB stick after boot are served correctly. Roots are created
    # if they don't exist so the registration never fails.
    #
    # ``show_files_listing`` has to stay on. Robyn 0.76's non-listing
    # mode installs a guard that joins the raw request path — still
    # percent-encoded — onto the directory and checks ``stat``. A space
    # arrives as ``%20``, the stat misses, and the guard rejects the
    # request before actix-files can decode it, so the download 302
    # lands on "Not found". Listing mode skips that guard. actix-files
    # percent-decodes the path itself and still refuses to leave the
    # mount. The listing page is a side effect on a LAN that already
    # serves these files without authentication.
    for streaming_route, streaming_dir in (
        ("/api/v1/media/raw/internal", str(DATA_ROOT)),
        ("/api/v1/media/raw/usb", str(settings.usb_mount_point.rstrip("/") or "/mnt/usb")),
        ("/api/v1/media/raw/host_mnt", "/mnt"),
    ):
        try:
            os.makedirs(streaming_dir, exist_ok=True)
        except OSError:
            # /mnt may be a read-only mountpoint when no USB is plugged in;
            # actix-files will just 404 for files that aren't there yet, so
            # the missing mkdir is harmless.
            pass
        app.serve_directory(
            route=streaming_route,
            directory_path=streaming_dir,
            show_files_listing=True,
        )

    # Serve frontend static files if they exist
    # Check multiple possible locations for frontend dist
    possible_paths = [
        # Docker container path
        "/app/frontend/dist",
        # Local development path (relative to this file)
        os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "..", "frontend", "dist")),
        # Alternative local path
        os.path.abspath(os.path.join(os.getcwd(), "frontend", "dist")),
    ]

    frontend_dist = None
    for path in possible_paths:
        if os.path.exists(path):
            frontend_dist = path
            break

    if frontend_dist:
        print(f"✅ Serving frontend from: {frontend_dist}")
        app.serve_directory(
            route="/",
            directory_path=frontend_dist,
            index_file="index.html",
            show_files_listing=False,
        )
    else:
        print(f"⚠️ Frontend not found in any of: {possible_paths}")

    return app


def run() -> None:
    """Run the DORIS backend server."""
    app = create_app()

    print_server_address = f"http://{settings.host}:{settings.port}".ljust(35)
    print_api_docs_address = f"http://{settings.host}:{settings.port}/docs".ljust(35)
    print(f"""
╔═══════════════════════════════════════════════════════════════╗
║                                                               ║
║   🐬 DORIS Backend Server                                     ║
║   Deep Ocean Research and Imaging System                      ║
║                                                               ║
║   Server: {print_server_address}                 ║
║   API Docs: {print_api_docs_address}               ║
║                                                               ║
╚═══════════════════════════════════════════════════════════════╝
    """)

    app.start(
        host=settings.host,
        port=settings.port,
    )


# Allow running directly with: python -m doris.main
if __name__ == "__main__":
    run()

