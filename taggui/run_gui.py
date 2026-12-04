import logging
import os
import sys
import traceback
import time
import warnings
import io
import threading
import faulthandler
import argparse
import subprocess
from pathlib import Path
from datetime import datetime

if len(sys.argv) > 1 and sys.argv[1] == '--taggui-opengl-probe':
    # Exercise the same QOpenGLWidget/native-window initialization that can
    # block indefinitely in a display driver's first show() call. This runs in
    # an isolated child so the launcher can time it out and choose software GL.
    os.environ['QT_OPENGL'] = 'desktop'
    from PySide6.QtWidgets import QApplication, QVBoxLayout, QWidget
    from PySide6.QtOpenGLWidgets import QOpenGLWidget

    probe_app = QApplication([])
    probe_window = QWidget()
    probe_window.setWindowTitle('TagGUI OpenGL probe')
    # Keep a real drawable area after layout margins are applied. An 8x8 host
    # collapsed the child to zero height and falsely rejected working drivers.
    probe_window.resize(64, 64)
    probe_window.move(-32000, -32000)
    probe_layout = QVBoxLayout(probe_window)
    probe_layout.setContentsMargins(0, 0, 0, 0)
    probe_gl_widget = QOpenGLWidget(probe_window)
    probe_layout.addWidget(probe_gl_widget)
    probe_window.show()
    probe_app.processEvents()
    probe_gl_widget.makeCurrent()
    probe_context = probe_gl_widget.context()
    probe_ok = bool(
        probe_gl_widget.isValid()
        and probe_context is not None
        and probe_context.isValid()
    )
    probe_gl_widget.doneCurrent()
    probe_window.close()
    raise SystemExit(0 if probe_ok else 2)

if (
    len(sys.argv) > 1
    and sys.argv[1] == '--taggui-model-download-worker'
):
    from auto_captioning.model_download_worker import main as download_model
    raise SystemExit(download_model(sys.argv[2:]))

CRASH_LOG_PATH = os.path.abspath('taggui_crash.log')
FATAL_LOG_PATH = os.path.abspath('taggui_fatal.log')
IMPORT_CRASH_LOG_PATH = os.path.abspath('taggui_import_crash.log')

try:
    from version import APP_DISPLAY_NAME, APP_NAME, __version__
except ImportError:
    from .version import APP_DISPLAY_NAME, APP_NAME, __version__


def _early_cli_has_flag(flag: str) -> bool:
    return any(str(arg).strip().lower() == flag for arg in sys.argv[1:])


# Suppress ffmpeg verbose output BEFORE any OpenCV imports
os.environ['OPENCV_FFMPEG_LOGLEVEL'] = '-8'
os.environ['OPENCV_LOG_LEVEL'] = 'SILENT'
os.environ.setdefault('QT_LOGGING_RULES', '*.debug=false;qt.multimedia*=false')
if _early_cli_has_flag('--fast-qt-startup'):
    os.environ['TAGGUI_FAST_QT_STARTUP'] = '1'
elif _early_cli_has_flag('--no-fast-qt-startup'):
    os.environ['TAGGUI_FAST_QT_STARTUP'] = '0'
if _early_cli_has_flag('--qt-system-colors'):
    os.environ['TAGGUI_DESKTOP_SETTINGS_AWARE'] = '1'
elif _early_cli_has_flag('--qt-plain-colors'):
    os.environ['TAGGUI_DESKTOP_SETTINGS_AWARE'] = '0'
if _early_cli_has_flag('--startup-profile'):
    os.environ['TAGGUI_STARTUP_PROFILE'] = '1'

if os.getenv('TAGGUI_FAST_QT_STARTUP', '1') != '0':
    os.environ.setdefault('QT_STYLE_OVERRIDE', 'Fusion')
    if (
        sys.platform.startswith('win')
        and os.getenv('TAGGUI_DESKTOP_SETTINGS_AWARE', '1') != '1'
    ):
        os.environ.setdefault('QT_QPA_PLATFORM', 'windows:darkmode=0')

# Bootstrap optional bundled media runtimes before UI imports.
try:
    from utils.video.mpv_runtime import bootstrap_mpv_runtime_search_paths
    bootstrap_mpv_runtime_search_paths()
except Exception:
    pass
try:
    from utils.video.vlc_runtime import bootstrap_vlc_runtime_search_paths
    bootstrap_vlc_runtime_search_paths()
except Exception:
    pass

try:
    from utils.pillow_plugins import ensure_pillow_plugins_registered
    ensure_pillow_plugins_registered()
except Exception:
    pass

def _report_import_failure(error):
    ts = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    import_details = str(error) + "\n" + traceback.format_exc()
    try:
        with open(IMPORT_CRASH_LOG_PATH, 'w', encoding='utf-8') as f:
            f.write(import_details)
    except Exception:
        pass
    append_log = globals().get('append_text_log')
    if append_log is not None:
        try:
            append_log(
                CRASH_LOG_PATH,
                "\n" + "=" * 80 + "\n"
                + f"{ts} | IMPORT EXCEPTION\n"
                + "=" * 80 + "\n"
                + import_details
                + "\n",
                max_bytes=512 * 1024,
                retain_days=2,
            )
        except Exception:
            pass
    else:
        try:
            with open(CRASH_LOG_PATH, 'a', encoding='utf-8') as f:
                f.write("\n" + "=" * 80 + "\n")
                f.write(f"{ts} | IMPORT EXCEPTION\n")
                f.write("=" * 80 + "\n")
                f.write(import_details)
                f.write("\n")
        except Exception:
            pass
    sys.exit(1)


try:
    from PySide6.QtGui import QImageReader, QSurfaceFormat
    from PySide6.QtWidgets import QApplication, QMessageBox
    from PySide6.QtCore import Qt, QLibraryInfo, QTimer, qInstallMessageHandler

    from utils.settings import settings
    from utils.load_options import LimitedLoadOptions
    from utils.diagnostic_logging import append_text_log
    from utils.instance_relay import (
        OpenRequestRelay,
        build_instance_server_name,
        forget_preferred_server_name,
        preferred_server_name,
        send_open_request,
    )
except Exception as error:
    _report_import_failure(error)


# Install a message handler to suppress QPainter warnings at Qt level
def qt_message_handler(msg_type, msg_context, msg_string):
    """Suppress Qt's QPainter debug messages."""
    if "QPainter" in msg_string or "Paint device returned engine" in msg_string:
        return
    # For development, uncomment to see other messages:
    # print(f"[Qt] {msg_string}")

qInstallMessageHandler(qt_message_handler)

_fatal_log_handle = None
ENABLE_FATAL_CRASH_DUMPS = os.getenv('TAGGUI_ENABLE_FAULTHANDLER', '0') == '1'
CRASH_LOG_MAX_BYTES = 512 * 1024
FATAL_LOG_MAX_BYTES = 2 * 1024 * 1024


def _append_crash_log(title: str, exc_info=None):
    """Append a timestamped crash entry to the crash log."""
    ts = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    try:
        if exc_info is None:
            body = traceback.format_exc()
        else:
            body = "".join(traceback.format_exception(*exc_info))
        append_text_log(
            CRASH_LOG_PATH,
            "\n" + "=" * 80 + "\n"
            + f"{ts} | {title}\n"
            + "=" * 80 + "\n"
            + body
            + "\n",
            max_bytes=CRASH_LOG_MAX_BYTES,
            retain_days=2,
        )
    except Exception as log_error:
        print(f"[CRASH] Failed to write crash log: {log_error}")
    print(f"[CRASH] Details written to: {CRASH_LOG_PATH}")


def install_crash_handlers():
    """Install Python/thread crash handlers; fatal dumps are opt-in."""
    global _fatal_log_handle
    if _fatal_log_handle is not None:
        return

    def _unhandled_exception(exc_type, exc_value, exc_traceback):
        _append_crash_log("UNHANDLED EXCEPTION", (exc_type, exc_value, exc_traceback))
        sys.__excepthook__(exc_type, exc_value, exc_traceback)

    def _thread_exception(args):
        thread_name = getattr(args.thread, 'name', 'unknown')
        _append_crash_log(
            f"THREAD EXCEPTION ({thread_name})",
            (args.exc_type, args.exc_value, args.exc_traceback),
        )

    sys.excepthook = _unhandled_exception
    threading.excepthook = _thread_exception

    # Optional: capture fatal/native crashes (C-extension aborts) with stack dumps.
    if ENABLE_FATAL_CRASH_DUMPS:
        try:
            append_text_log(
                FATAL_LOG_PATH,
                "",
                max_bytes=FATAL_LOG_MAX_BYTES,
                retain_days=2,
            )
            _fatal_log_handle = open(FATAL_LOG_PATH, 'a', encoding='utf-8', buffering=1)
            _fatal_log_handle.write(
                "\n" + "=" * 80 + "\n"
                f"{datetime.now().isoformat()} | SESSION START pid={os.getpid()}\n"
                + "=" * 80 + "\n"
            )
            faulthandler.enable(file=_fatal_log_handle, all_threads=True)
            print(f"[CRASH] Fatal trace dumps enabled: {FATAL_LOG_PATH}")
        except Exception as e:
            print(f"[WARNING] Could not enable faulthandler: {e}")


def suppress_warnings():
    """Suppress all warnings when not in a development environment."""
    environment = os.getenv('TAGGUI_ENVIRONMENT')
    if environment == 'development':
        print('Running in development environment.')
        return
    logging.getLogger('exifread').setLevel(logging.ERROR)
    logging.basicConfig(level=logging.ERROR)
    warnings.simplefilter('ignore')
    try:
        transformers_module = sys.modules.get('transformers')
        if transformers_module is not None:
            transformers_module.logging.set_verbosity_error()
    except Exception:
        pass
    try:
        import auto_gptq
        auto_gptq_logger = logging.getLogger(auto_gptq.modeling._base.__name__)
        auto_gptq_logger.setLevel(logging.ERROR)
    except ImportError:
        pass


def _configure_qt_graphics_stack():
    """Apply low-risk Qt graphics hints before QApplication is created."""
    if sys.platform.startswith('win'):
        explicit_backend = str(os.getenv('QT_OPENGL', '') or '').strip()
        skip_probe = os.getenv('TAGGUI_SKIP_OPENGL_PROBE', '0') == '1'
        if not explicit_backend and not skip_probe:
            try:
                timeout_seconds = max(
                    1.0,
                    float(os.getenv('TAGGUI_OPENGL_PROBE_TIMEOUT_SECONDS', '6') or 6),
                )
            except (TypeError, ValueError):
                timeout_seconds = 6.0

            probe_started = time.perf_counter()
            probe_command = [
                sys.executable,
                str(Path(__file__).resolve()),
                '--taggui-opengl-probe',
            ]
            probe_env = os.environ.copy()
            probe_env['QT_OPENGL'] = 'desktop'
            probe_process = None
            try:
                probe_process = subprocess.Popen(
                    probe_command,
                    env=probe_env,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
                )
                probe_returncode = probe_process.wait(timeout=timeout_seconds)
                probe_ok = probe_returncode == 0
                probe_reason = f'exit={probe_returncode}'
            except subprocess.TimeoutExpired:
                probe_ok = False
                probe_reason = f'timeout>{timeout_seconds:.1f}s'
                # A Windows venv python.exe can be a launcher with the real base
                # interpreter as its child. Kill the whole probe tree so a wedged
                # NVIDIA driver call cannot survive the fallback decision.
                if probe_process is not None:
                    try:
                        subprocess.run(
                            [
                                'taskkill.exe',
                                '/PID',
                                str(probe_process.pid),
                                '/T',
                                '/F',
                            ],
                            stdin=subprocess.DEVNULL,
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                            timeout=3.0,
                            check=False,
                            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
                        )
                    except Exception:
                        try:
                            probe_process.kill()
                        except Exception:
                            pass
            except Exception as probe_error:
                probe_ok = False
                probe_reason = type(probe_error).__name__

            probe_elapsed_ms = (time.perf_counter() - probe_started) * 1000.0
            if probe_ok:
                print(f'[STARTUP] Native OpenGL probe passed in {probe_elapsed_ms:.0f}ms')
            else:
                os.environ['QT_OPENGL'] = 'software'
                print(
                    '[STARTUP] Native OpenGL probe failed '
                    f'({probe_reason}, {probe_elapsed_ms:.0f}ms); using software OpenGL'
                )

        # Keep Qt on native desktop OpenGL for the shared QOpenGLWidget-based paths.
        os.environ.setdefault('QT_OPENGL', 'desktop')

    try:
        format_hint = QSurfaceFormat()
        format_hint.setAlphaBufferSize(0)
        format_hint.setSwapInterval(1)
        QSurfaceFormat.setDefaultFormat(format_hint)
    except Exception:
        pass


def _parse_startup_launch_args(
    argv: list[str] | None = None,
) -> tuple[Path | None, str | None, bool, LimitedLoadOptions | None]:
    """Resolve an optional startup folder/file target and reuse mode from CLI args."""
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument('target', nargs='?')
    parser.add_argument('--open', dest='open_target')
    parser.add_argument('--reuse-instance', action='store_true')
    parser.add_argument('--fast-qt-startup', action='store_true')
    parser.add_argument('--no-fast-qt-startup', action='store_true')
    parser.add_argument('--qt-system-colors', action='store_true')
    parser.add_argument('--qt-plain-colors', action='store_true')
    parser.add_argument('--startup-profile', action='store_true')
    parser.add_argument('--startup-ready-file')
    parser.add_argument('--background-validation-delay-ms', type=int)
    parser.add_argument('--limited-validation-delay-ms', type=int)
    parser.add_argument('--skip-limited-validation', action='store_true')
    parser.add_argument('--secondary-restore-delay-ms', type=int)
    parser.add_argument('--auto-marking-delay-ms', type=int)
    parser.add_argument('--limit', type=int)
    parser.add_argument('--sort-by', choices=['mtime', 'name', 'rating'])
    parser.add_argument('--sort-dir', choices=['asc', 'desc', 'ASC', 'DESC'])
    parsed, extras = parser.parse_known_args(list(argv or []))

    if parsed.startup_ready_file:
        os.environ['TAGGUI_STARTUP_READY_FILE'] = str(parsed.startup_ready_file)

    if parsed.startup_profile:
        os.environ['TAGGUI_STARTUP_PROFILE'] = '1'
    if parsed.background_validation_delay_ms is not None:
        os.environ['TAGGUI_BACKGROUND_VALIDATION_DELAY_MS'] = str(max(0, int(parsed.background_validation_delay_ms)))
    if parsed.limited_validation_delay_ms is not None:
        os.environ['TAGGUI_LIMITED_VALIDATION_DELAY_MS'] = str(max(0, int(parsed.limited_validation_delay_ms)))
    if parsed.skip_limited_validation:
        os.environ['TAGGUI_SKIP_LIMITED_VALIDATION'] = '1'
    if parsed.secondary_restore_delay_ms is not None:
        os.environ['TAGGUI_SECONDARY_RESTORE_DELAY_MS'] = str(max(0, int(parsed.secondary_restore_delay_ms)))
    if parsed.auto_marking_delay_ms is not None:
        delay_value = str(max(0, int(parsed.auto_marking_delay_ms)))
        os.environ['TAGGUI_AUTO_MARKING_STARTUP_DELAY_MS'] = delay_value
        os.environ['TAGGUI_AUTO_MARKING_RESTORE_DELAY_MS'] = delay_value

    load_options = None
    if parsed.limit is not None:
        load_options = LimitedLoadOptions(
            limit=int(parsed.limit),
            sort_by=str(parsed.sort_by or 'mtime'),
            sort_dir=str(parsed.sort_dir or ''),
        ).normalized()
        if load_options is None:
            print(f"[STARTUP] Ignoring invalid --limit value: {parsed.limit}")
        else:
            print(f"[STARTUP] Limited folder view requested: {load_options.describe()}")

    def _normalize_target_text(value: str) -> str:
        text = str(value or '').strip()
        if len(text) >= 2 and text[0] == text[-1] and text[0] in {'"', "'"}:
            return text[1:-1].strip()
        if text.endswith('"') and '"' not in text[:-1]:
            return text[:-1].strip()
        if text.endswith("'") and "'" not in text[:-1]:
            return text[:-1].strip()
        return text

    non_flag_extras = [str(extra) for extra in extras if not str(extra).startswith('--')]
    raw_target = parsed.open_target or parsed.target
    candidate_targets: list[str] = []
    if raw_target:
        if non_flag_extras:
            candidate_targets.append(" ".join([str(raw_target), *non_flag_extras]))
        candidate_targets.append(str(raw_target))
    elif non_flag_extras:
        candidate_targets.append(" ".join(non_flag_extras))
        candidate_targets.extend(non_flag_extras)

    seen_targets: set[str] = set()
    candidate_targets = [
        normalized
        for normalized in (_normalize_target_text(value) for value in candidate_targets)
        if normalized and not (normalized in seen_targets or seen_targets.add(normalized))
    ]
    if not candidate_targets:
        return None, None, bool(parsed.reuse_instance), load_options

    for target_text in candidate_targets:
        candidate = Path(target_text).expanduser()
        try:
            candidate = candidate.resolve()
        except Exception:
            candidate = candidate.absolute()

        if candidate.is_dir():
            if raw_target and target_text != _normalize_target_text(str(raw_target)):
                print(f"[STARTUP] Reconstructed split startup target: {target_text}")
            return candidate, None, bool(parsed.reuse_instance), load_options
        if candidate.is_file():
            if raw_target and target_text != _normalize_target_text(str(raw_target)):
                print(f"[STARTUP] Reconstructed split startup target: {target_text}")
            return candidate.parent, str(candidate), bool(parsed.reuse_instance), load_options

    print(f"[STARTUP] Ignoring missing startup target: {candidate_targets[0]}")
    return None, None, bool(parsed.reuse_instance), load_options


def run_gui(argv: list[str] | None = None):
    startup_origin = time.perf_counter()

    def _log_startup(label: str):
        elapsed_ms = (time.perf_counter() - startup_origin) * 1000.0
        print(f"[STARTUP] {label}: {elapsed_ms:.0f}ms")

    startup_directory, startup_select_path, reuse_instance, startup_load_options = _parse_startup_launch_args(argv)
    target_server_name = (
        preferred_server_name()
        if reuse_instance and startup_directory is not None and startup_load_options is None
        else ''
    )

    def _forward_request():
        if send_open_request(
            server_name=target_server_name,
            directory_path=startup_directory,
            select_path=startup_select_path,
        ):
            return True
        forget_preferred_server_name(target_server_name)
        return False

    if target_server_name and sys.platform == 'win32':
        # The blocking Windows named-pipe client works before QApplication.
        # Other Qt platforms keep the established post-application handoff.
        if _forward_request():
            return 0
        target_server_name = ''

    try:
        from widgets.main_window import MainWindow
    except Exception as error:
        _report_import_failure(error)
    _configure_qt_graphics_stack()
    _log_startup("args-ready")
    print(
        "[STARTUP] Qt startup env: "
        f"fast_qt_startup={os.getenv('TAGGUI_FAST_QT_STARTUP', '1')}, "
        f"QT_QPA_PLATFORM={os.getenv('QT_QPA_PLATFORM', '') or '<default>'}, "
        f"QT_STYLE_OVERRIDE={os.getenv('QT_STYLE_OVERRIDE', '') or '<default>'}, "
        f"desktop_settings_aware={os.getenv('TAGGUI_DESKTOP_SETTINGS_AWARE', '1')}, "
        f"background_validation_delay_ms={os.getenv('TAGGUI_BACKGROUND_VALIDATION_DELAY_MS', '5000')}, "
        f"limited_validation_delay_ms={os.getenv('TAGGUI_LIMITED_VALIDATION_DELAY_MS', '<adaptive>')}, "
        f"secondary_restore_delay_ms={os.getenv('TAGGUI_SECONDARY_RESTORE_DELAY_MS', '<default>')}, "
        f"auto_marking_delay_ms={os.getenv('TAGGUI_AUTO_MARKING_STARTUP_DELAY_MS', '6000')}"
    )

    try:
        if os.getenv('TAGGUI_DESKTOP_SETTINGS_AWARE', '1') != '1':
            QApplication.setDesktopSettingsAware(False)
    except Exception:
        pass

    if os.getenv('TAGGUI_CONSTRAIN_QT_PLUGIN_PATH', '0') == '1':
        try:
            plugin_path = QLibraryInfo.path(QLibraryInfo.LibraryPath.PluginsPath)
            if plugin_path:
                QApplication.setLibraryPaths([plugin_path])
                print(f"[STARTUP] Qt plugin path: {plugin_path}")
        except Exception as plugin_error:
            print(f"[STARTUP] Qt plugin path setup failed: {plugin_error}")

    app = QApplication([])
    _log_startup("qapplication-created")
    # The application name is shown in the taskbar.
    app.setApplicationName(APP_NAME)
    # The application display name is shown in the title bar.
    app.setApplicationDisplayName(APP_DISPLAY_NAME)
    app.setApplicationVersion(__version__)
    _log_startup("app-metadata-ready")
    app.setStyle('Fusion')
    _log_startup("app-style-ready")
    # Disable the allocation limit to allow loading large images.
    QImageReader.setAllocationLimit(0)
    _log_startup("image-reader-ready")

    if target_server_name and _forward_request():
        return 0

    relay_server_name = build_instance_server_name()
    relay = OpenRequestRelay(relay_server_name, parent=app)
    relay_started = relay.start()
    _log_startup("relay-ready")

    main_window = MainWindow(
        app,
        startup_directory=startup_directory,
        startup_select_path=startup_select_path,
        startup_load_options=startup_load_options,
        relay_server_name=relay_server_name if relay_started else '',
    )
    _log_startup("main-window-ready")
    if relay_started:
        relay.open_request_received.connect(main_window.handle_instance_open_request)
        app.aboutToQuit.connect(lambda: forget_preferred_server_name(relay_server_name))
        app.aboutToQuit.connect(relay.stop)
    main_window.show()
    try:
        app.processEvents()
        ready_file = str(os.getenv('TAGGUI_STARTUP_READY_FILE', '') or '').strip()
        if ready_file:
            Path(ready_file).touch()
    except Exception as ready_error:
        print(f"[STARTUP] Could not signal launcher readiness: {ready_error}")
    _log_startup("main-window-shown")

    if os.getenv('TAGGUI_STARTUP_PROFILE', '0') == '1':
        QTimer.singleShot(0, lambda: _log_startup("event-loop-first-tick"))
        QTimer.singleShot(100, lambda: _log_startup("event-loop-100ms"))
        QTimer.singleShot(1000, lambda: _log_startup("event-loop-1000ms"))

    def _warm_thumbnail_cache():
        # Warm after first paint so cache setup never delays window visibility.
        try:
            from utils.thumbnail_cache import get_thumbnail_cache
            get_thumbnail_cache()
        except Exception as cache_error:
            print(f"[CACHE INIT] Warmup failed: {cache_error}")

    try:
        thumbnail_warmup_delay_ms = max(
            0,
            int(os.getenv('TAGGUI_THUMBNAIL_CACHE_WARMUP_DELAY_MS', '1500') or 1500),
        )
    except (TypeError, ValueError):
        thumbnail_warmup_delay_ms = 1500
    QTimer.singleShot(thumbnail_warmup_delay_ms, _warm_thumbnail_cache)

    # Install signal handler for console close (Windows Ctrl+C, terminal close, etc.)
    def signal_handler(signum, frame):
        print("\n[SHUTDOWN] Console closing, saving settings...")
        # Save settings directly (closeEvent might not fire during forced shutdown)
        main_window._save_main_window_layout_settings()
        geom = main_window._session_settings_value('geometry', None, value_type=bytes)
        state = main_window._session_settings_value('window_state', None, value_type=bytes)
        print(f"[SHUTDOWN] Saving geometry: {len(geom) if geom else 0} bytes")
        print(f"[SHUTDOWN] Saving state: {len(state) if state else 0} bytes")
        if hasattr(main_window, 'toolbar_manager'):
            settings.setValue('fixed_marker_size', main_window.toolbar_manager.fixed_marker_size_spinbox.value())
        settings.sync()  # Force write to disk
        print("[SHUTDOWN] Settings saved and synced")
        if hasattr(main_window, 'shutdown_background_workers'):
            main_window.shutdown_background_workers()
        # Now close and exit
        main_window.close()
        sys.exit(0)

    import signal
    signal.signal(signal.SIGINT, signal_handler)  # Ctrl+C
    signal.signal(signal.SIGTERM, signal_handler)  # Termination signal

    # Windows-specific: handle console window close
    if sys.platform == 'win32':
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)

        # Console control handler function type
        HANDLER_ROUTINE = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.DWORD)

        @HANDLER_ROUTINE
        def windows_console_handler(event):
            if event in (0, 2, 5, 6):  # CTRL_C, CTRL_CLOSE, CTRL_LOGOFF, CTRL_SHUTDOWN
                print("\n[SHUTDOWN] Console closing, saving settings...")
                # Save settings directly (closeEvent might not fire during forced shutdown)
                main_window._save_main_window_layout_settings()
                geom = main_window._session_settings_value('geometry', None, value_type=bytes)
                state = main_window._session_settings_value('window_state', None, value_type=bytes)
                print(f"[SHUTDOWN] Saving geometry: {len(geom) if geom else 0} bytes")
                print(f"[SHUTDOWN] Saving state: {len(state) if state else 0} bytes")
                if hasattr(main_window, 'toolbar_manager'):
                    settings.setValue('fixed_marker_size', main_window.toolbar_manager.fixed_marker_size_spinbox.value())
                settings.sync()  # Force write to disk
                print("[SHUTDOWN] Settings saved and synced")
                if hasattr(main_window, 'shutdown_background_workers'):
                    main_window.shutdown_background_workers()
                main_window.close()
                return True
            return False

        try:
            kernel32.SetConsoleCtrlHandler(windows_console_handler, True)
        except Exception as e:
            print(f"[WARNING] Could not install Windows console handler: {e}")

    # Native hangs need a trace before the user force-closes the process.
    # A healthy GUI rearms this independent faulthandler watchdog every second.
    hang_watchdog = None
    if ENABLE_FATAL_CRASH_DUMPS and _fatal_log_handle is not None:
        hang_watchdog = QTimer(app)
        hang_watchdog.setInterval(1000)

        def rearm_hang_watchdog():
            faulthandler.dump_traceback_later(
                15, repeat=True, file=_fatal_log_handle, exit=False,
            )

        hang_watchdog.timeout.connect(rearm_hang_watchdog)
        rearm_hang_watchdog()
        hang_watchdog.start()

    try:
        exit_code = int(app.exec())
    finally:
        if hang_watchdog is not None:
            hang_watchdog.stop()
            faulthandler.cancel_dump_traceback_later()
    if hasattr(main_window, 'shutdown_background_workers'):
        main_window.shutdown_background_workers()
    # Some third-party/background worker threads can linger and delay process
    # termination for minutes. Give them a short grace window, then hard-exit.
    deadline = time.time() + 1.2
    while time.time() < deadline:
        alive_workers = [
            t for t in threading.enumerate()
            if t is not threading.main_thread() and t.is_alive() and not t.daemon
        ]
        if not alive_workers:
            return exit_code
        time.sleep(0.05)
    alive_workers = [
        t for t in threading.enumerate()
        if t is not threading.main_thread() and t.is_alive() and not t.daemon
    ]
    if alive_workers:
        print(f"[SHUTDOWN] Forcing fast exit; lingering threads: {len(alive_workers)}")
        os._exit(exit_code)
    return exit_code


if __name__ == '__main__':
    from multiprocessing import freeze_support
    # Suppress all warnings when not in a development environment.
    freeze_support()
    suppress_warnings()
    install_crash_handlers()
    try:
        sys.exit(run_gui(sys.argv[1:]))
    except Exception as exception:
        _append_crash_log("TOP-LEVEL EXCEPTION", sys.exc_info())
        # DON'T clear settings on every crash - only show error
        # settings.clear()  # REMOVED: This destroys user's recent files/settings on any crash
        error_message_box = QMessageBox()
        error_message_box.setWindowTitle('Error')
        error_message_box.setIcon(QMessageBox.Icon.Critical)
        error_message_box.setText(str(exception))
        error_message_box.setDetailedText(traceback.format_exc())
        error_message_box.exec()
        print(f"[CRASH] Fatal trace dump path: {FATAL_LOG_PATH}")
        sys.exit(1)
