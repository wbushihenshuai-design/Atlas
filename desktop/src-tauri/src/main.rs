#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

use std::fs;
use std::io::{Read, Write};
use std::net::{SocketAddr, TcpListener, TcpStream};
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Stdio};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};
use std::thread;
use std::time::{Duration, Instant};

use tauri::menu::{Menu, MenuItem, PredefinedMenuItem};
use tauri::tray::{MouseButton, MouseButtonState, TrayIconBuilder, TrayIconEvent};
use tauri::{AppHandle, Manager, WebviewUrl, WindowEvent};
use tauri_plugin_global_shortcut::{Code, GlobalShortcutExt, Modifiers, Shortcut, ShortcutState};

#[cfg(target_os = "windows")]
use std::os::windows::process::CommandExt;

#[cfg(target_os = "windows")]
const CREATE_NO_WINDOW: u32 = 0x0800_0000;

struct EngineState {
    child: Mutex<Option<Child>>,
    port: Mutex<u16>,
    quitting: AtomicBool,
}

impl EngineState {
    fn new() -> Self {
        Self {
            child: Mutex::new(None),
            port: Mutex::new(8109),
            quitting: AtomicBool::new(false),
        }
    }

    fn stop_child(&self) {
        if let Ok(mut guard) = self.child.lock() {
            if let Some(mut child) = guard.take() {
                let pid = child.id();
                #[cfg(target_os = "windows")]
                {
                    let _ = Command::new("taskkill")
                        .args(["/PID", &pid.to_string(), "/T", "/F"])
                        .creation_flags(CREATE_NO_WINDOW)
                        .stdout(Stdio::null())
                        .stderr(Stdio::null())
                        .status();
                }
                let _ = child.kill();
                let _ = child.wait();
            }
        }
    }
}

fn is_atlas_root(dir: &Path) -> bool {
    dir.join("deploy")
        .join("compose")
        .join("serve_workbench.py")
        .is_file()
        && dir.join("hud").join("index.html").is_file()
}


/// Locate the writable Atlas runtime directory:
/// 1. `ATLAS_ROOT` environment override;
/// 2. Bundled `atlas-core` inside Tauri installer resources -> synced to user data dir;
/// 3. Ancestor walk from `current_exe()` or `current_dir()` (local git checkout / portable dir).
fn resolve_atlas_root(app: &AppHandle) -> Option<(PathBuf, Option<PathBuf>)> {
    if let Ok(explicit) = std::env::var("ATLAS_ROOT") {
        let p = PathBuf::from(explicit);
        if is_atlas_root(&p) {
            return Some((p, None));
        }
    }

    if let Ok(res_dir) = app.path().resource_dir() {
        let bundle_tar = res_dir.join("atlas-bundle.tar.gz");
        if bundle_tar.is_file() {
            if let Ok(app_data) = app.path().app_local_data_dir() {
                let runtime_dir = app_data.join("runtime");
                let writable_root = runtime_dir.join("atlas-core");
                let ver_stamp = runtime_dir.join(".bundle_version");
                let cur_ver = env!("CARGO_PKG_VERSION");
                let need_extract = !is_atlas_root(&writable_root)
                    || fs::read_to_string(&ver_stamp).unwrap_or_default().trim() != cur_ver;
                if need_extract {
                    set_boot_status(
                        app,
                        "首次启动：正在解压内置智能体与语音运行环境…",
                        "内置独立 Python 3.12，无需本机额外安装环境…",
                        false,
                    );
                    let _ = fs::create_dir_all(&runtime_dir);
                    if let Ok(file) = fs::File::open(&bundle_tar) {
                        let gz = flate2::read::GzDecoder::new(file);
                        let mut archive = tar::Archive::new(gz);
                        let _ = archive.unpack(&runtime_dir);
                        let _ = fs::write(&ver_stamp, cur_ver);
                    }
                }
                let extracted_py = if cfg!(target_os = "windows") {
                    runtime_dir.join("python").join("python.exe")
                } else {
                    runtime_dir.join("python").join("bin").join("python3")
                };
                #[cfg(unix)]
                {
                    use std::os::unix::fs::PermissionsExt;
                    if let Ok(meta) = fs::metadata(&extracted_py) {
                        let mut perms = meta.permissions();
                        perms.set_mode(0o755);
                        let _ = fs::set_permissions(&extracted_py, perms);
                    }
                }
                if is_atlas_root(&writable_root) {
                    let py_opt = if extracted_py.is_file() { Some(extracted_py) } else { None };
                    return Some((writable_root, py_opt));
                }
            }
        }
    }

    let mut starts: Vec<PathBuf> = Vec::new();
    if let Ok(exe) = std::env::current_exe() {
        if let Some(p) = exe.parent() {
            starts.push(p.to_path_buf());
        }
    }
    if let Ok(cwd) = std::env::current_dir() {
        starts.push(cwd);
    }
    for start in starts {
        let mut cur: Option<&Path> = Some(start.as_path());
        while let Some(dir) = cur {
            if is_atlas_root(dir) {
                return Some((dir.to_path_buf(), None));
            }
            cur = dir.parent();
        }
    }
    None
}

fn venv_python_path(root: &Path) -> PathBuf {
    if cfg!(target_os = "windows") {
        root.join(".venv").join("Scripts").join("python.exe")
    } else {
        root.join(".venv").join("bin").join("python")
    }
}

fn find_system_python() -> Option<PathBuf> {
    let candidates: &[&str] = if cfg!(target_os = "windows") {
        &["python", "python3"]
    } else {
        &["python3", "python"]
    };
    for name in candidates {
        let mut cmd = Command::new(name);
        cmd.args(["-c", "import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)"])
            .stdout(Stdio::null())
            .stderr(Stdio::null());
        #[cfg(target_os = "windows")]
        cmd.creation_flags(CREATE_NO_WINDOW);
        if let Ok(st) = cmd.status() {
            if st.success() {
                return Some(PathBuf::from(name));
            }
        }
    }
    None
}

fn http_get_ok(port: u16, path: &str, timeout_ms: u64) -> bool {
    let addr = SocketAddr::from(([127, 0, 0, 1], port));
    let Ok(mut stream) = TcpStream::connect_timeout(&addr, Duration::from_millis(timeout_ms)) else {
        return false;
    };
    let _ = stream.set_read_timeout(Some(Duration::from_millis(timeout_ms)));
    let _ = stream.set_write_timeout(Some(Duration::from_millis(timeout_ms)));
    let req = format!(
        "GET {} HTTP/1.1\r\nHost: localhost:{}\r\nConnection: close\r\n\r\n",
        path, port
    );
    if stream.write_all(req.as_bytes()).is_err() {
        return false;
    }
    let mut buf = [0u8; 256];
    let Ok(n) = stream.read(&mut buf) else {
        return false;
    };
    let head = String::from_utf8_lossy(&buf[..n]);
    head.starts_with("HTTP/1.1 200") || head.starts_with("HTTP/1.0 200")
}

fn choose_engine_port(preferred: u16) -> (u16, bool) {
    if http_get_ok(preferred, "/api/atlas/setup", 280) {
        return (preferred, true);
    }
    if TcpListener::bind(("127.0.0.1", preferred)).is_ok() {
        return (preferred, false);
    }
    if let Ok(sock) = TcpListener::bind(("127.0.0.1", 0)) {
        if let Ok(addr) = sock.local_addr() {
            return (addr.port(), false);
        }
    }
    (preferred, false)
}

fn load_or_create_token(root: &Path) -> String {
    let data_dir = root.join("data");
    let _ = fs::create_dir_all(&data_dir);
    let tok_file = data_dir.join(".gateway_token");
    if let Ok(existing) = fs::read_to_string(&tok_file) {
        let t = existing.trim();
        if t.len() >= 16 {
            return t.to_string();
        }
    }
    let nanos = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_nanos())
        .unwrap_or(1);
    let token = format!("atls_desk_{:x}_{}", nanos, std::process::id());
    let _ = fs::write(&tok_file, &token);
    token
}

fn set_boot_status(app: &AppHandle, msg: &str, detail: &str, is_err: bool) {
    if let Some(win) = app.get_webview_window("main") {
        let js = format!(
            "if(window.__atlasSetStatus)window.__atlasSetStatus({},{},{});",
            serde_json::to_string(msg).unwrap_or_else(|_| "\"\"".into()),
            serde_json::to_string(detail).unwrap_or_else(|_| "\"\"".into()),
            if is_err { "true" } else { "false" }
        );
        let _ = win.eval(&js);
    }
}

fn show_and_focus_main(app: &AppHandle) {
    if let Some(win) = app.get_webview_window("main") {
        let _ = win.show();
        let _ = win.unminimize();
        let _ = win.set_focus();
    }
}

fn spawn_or_attach_engine(app: AppHandle, state: Arc<EngineState>, force_restart: bool) {
    thread::spawn(move || {
        if force_restart {
            state.stop_child();
            if let Some(win) = app.get_webview_window("main") {
                let _ = win.navigate("tauri://localhost".parse().unwrap_or_else(|_| {
                    "about:blank".parse().unwrap()
                }));
            }
            thread::sleep(Duration::from_millis(250));
        }

        let (port, already_running) = choose_engine_port(8109);
        if let Ok(mut p) = state.port.lock() {
            *p = port;
        }

        if already_running && !force_restart {
            let hud_url = format!("http://localhost:{}/hud/?desktop=1", port);
            if let Some(win) = app.get_webview_window("main") {
                if let Ok(parsed) = hud_url.parse() {
                    let _ = win.navigate(parsed);
                }
            }
            return;
        }

        let Some((root, bundled_py)) = resolve_atlas_root(&app) else {
            set_boot_status(
                &app,
                "未找到 Atlas 本地引擎目录",
                "请将客户端置于 Atlas 目录内，或安装完整版桌面安装包（可设置环境变量 ATLAS_ROOT 指定路径）。",
                true,
            );
            return;
        };

        let python_bin = if let Some(bp) = bundled_py {
            bp
        } else {
            let vpy = venv_python_path(&root);
            if vpy.is_file() {
                vpy
            } else if let Some(sys_py) = find_system_python() {
                set_boot_status(
                    &app,
                    "首次启动：正在自动初始化本机智能体与离线语音环境…",
                    "仅首次运行执行一次（自动配置虚拟环境与依赖），请稍候…",
                    false,
                );
                let mut boot_cmd = Command::new(&sys_py);
                boot_cmd
                    .current_dir(&root)
                    .args(["scripts/jarvis_bootstrap.py", "init", "--skip-browser"])
                    .stdout(Stdio::null())
                    .stderr(Stdio::null());
                #[cfg(target_os = "windows")]
                boot_cmd.creation_flags(CREATE_NO_WINDOW);
                let _ = boot_cmd.status();
                if vpy.is_file() {
                    vpy
                } else {
                    sys_py
                }
            } else {
                set_boot_status(
                    &app,
                    "未检测到本机 Python >= 3.11 运行时",
                    "请下载带内置运行时的 Atlas Setup 安装包，或安装 Python 3.12 后重试。",
                    true,
                );
                return;
            }
        };

        set_boot_status(
            &app,
            "正在启动本机 J.A.R.V.I.S 全息内核…",
            &format!("本地安全回路 127.0.0.1:{}", port),
            false,
        );

        let token = load_or_create_token(&root);
        let entry = root
            .join("deploy")
            .join("compose")
            .join("serve_workbench.py");

        let mut cmd = Command::new(&python_bin);
        cmd.current_dir(&root)
            .arg(&entry)
            .env("PYTHONPATH", &root)
            .env("PYTHONUNBUFFERED", "1")
            .env("PYTHONUTF8", "1")
            .env("PYTHONIOENCODING", "utf-8")
            .env("ATLAS_SLIM_MODE", "1")
            .env("ATLAS_DESKTOP_APP", "1")
            .env("ATLAS_WORKBENCH_BIND_HOST", "127.0.0.1")
            .env("ATLAS_WORKBENCH_PORT", port.to_string())
            .env("ATLAS_WORKBENCH_TRUST_SUBNETS", "127.0.0.0/8,::1/128")
            .env("ATLAS_GATEWAY_TOKEN", &token)
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::null());

        #[cfg(target_os = "windows")]
        cmd.creation_flags(CREATE_NO_WINDOW);

        match cmd.spawn() {
            Ok(child) => {
                if let Ok(mut guard) = state.child.lock() {
                    *guard = Some(child);
                }
            }
            Err(err) => {
                set_boot_status(
                    &app,
                    "启动本地内核失败",
                    &format!("{}: {}", python_bin.display(), err),
                    true,
                );
                return;
            }
        }

        let deadline = Instant::now() + Duration::from_secs(45);
        while Instant::now() < deadline {
            if state.quitting.load(Ordering::Relaxed) {
                return;
            }
            if http_get_ok(port, "/api/atlas/setup", 300) {
                let hud_url = format!("http://localhost:{}/hud/?desktop=1", port);
                if let Some(win) = app.get_webview_window("main") {
                    if let Ok(parsed) = hud_url.parse() {
                        let _ = win.navigate(parsed);
                    } else {
                        let _ = win.eval(&format!("window.location.replace({:?});", hud_url));
                    }
                }
                return;
            }
            thread::sleep(Duration::from_millis(160));
        }

        set_boot_status(
            &app,
            "本地内核启动超时",
            "请右键右下角系统托盘图标选择「重启本地内核」重试。",
            true,
        );
    });
}

fn main() {
    // Auto-approve hardware microphone & instant voice playback inside Windows 11 WebView2
    #[cfg(target_os = "windows")]
    {
        if std::env::var_os("WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS").is_none() {
            std::env::set_var(
                "WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS",
                "--autoplay-policy=no-user-gesture-required --use-fake-ui-for-media-stream",
            );
        }
    }

    let engine_state = Arc::new(EngineState::new());
    let state_for_setup = Arc::clone(&engine_state);
    let state_for_win = Arc::clone(&engine_state);

    tauri::Builder::default()
        .plugin(tauri_plugin_single_instance::init(|app, _args, _cwd| {
            show_and_focus_main(app);
        }))
        .plugin(
            tauri_plugin_global_shortcut::Builder::new()
                .with_handler(|app, _shortcut, event| {
                    if event.state() == ShortcutState::Pressed {
                        if let Some(win) = app.get_webview_window("main") {
                            let visible = win.is_visible().unwrap_or(false);
                            let focused = win.is_focused().unwrap_or(false);
                            if visible && focused {
                                let _ = win.hide();
                            } else {
                                show_and_focus_main(app);
                            }
                        }
                    }
                })
                .build(),
        )
        .setup(move |app| {
            let handle = app.handle().clone();

            // Register global hotkey Alt+Space (fallback Ctrl+Shift+Space if occupied)
            let alt_space = Shortcut::new(Some(Modifiers::ALT), Code::Space);
            if app.global_shortcut().register(alt_space).is_err() {
                let fallback = Shortcut::new(Some(Modifiers::CONTROL | Modifiers::SHIFT), Code::Space);
                let _ = app.global_shortcut().register(fallback);
            }

            // Build native System Tray menu
            let item_show = MenuItem::with_id(app, "show", if cfg!(target_os = "macos") { "打开 Atlas 全息台 (Option+Space)" } else { "打开 Atlas 全息台 (Alt+Space)" }, true, None::<&str>)?;
            let item_reload = MenuItem::with_id(app, "reload", "重新加载界面", true, None::<&str>)?;
            let item_restart = MenuItem::with_id(app, "restart", "重启本地智能体内核", true, None::<&str>)?;
            let sep = PredefinedMenuItem::separator(app)?;
            let item_quit = MenuItem::with_id(app, "quit", "退出 Atlas", true, None::<&str>)?;
            let menu = Menu::with_items(app, &[&item_show, &item_reload, &item_restart, &sep, &item_quit])?;

            let tray_state = Arc::clone(&state_for_setup);
            let mut tray_builder = TrayIconBuilder::new()
                .menu(&menu)
                .tooltip("ATLAS · J.A.R.V.I.S 本地智能体")
                .show_menu_on_left_click(false)
                .on_menu_event(move |app, event| match event.id().as_ref() {
                    "show" => show_and_focus_main(app),
                    "reload" => {
                        let port = *tray_state.port.lock().unwrap_or_else(|e| e.into_inner());
                        if let Some(win) = app.get_webview_window("main") {
                            if let Ok(u) = format!("http://localhost:{}/hud/?desktop=1", port).parse() {
                                let _ = win.navigate(u);
                            }
                        }
                        show_and_focus_main(app);
                    }
                    "restart" => {
                        show_and_focus_main(app);
                        if let Some(win) = app.get_webview_window("main") {
                            let _ = win.navigate(
                                match WebviewUrl::App("index.html".into()) {
                                    WebviewUrl::App(_) => "tauri://localhost".parse().unwrap_or_else(|_| "about:blank".parse().unwrap()),
                                    _ => "about:blank".parse().unwrap(),
                                },
                            );
                        }
                        spawn_or_attach_engine(app.clone(), Arc::clone(&tray_state), true);
                    }
                    "quit" => {
                        tray_state.quitting.store(true, Ordering::Relaxed);
                        tray_state.stop_child();
                        app.exit(0);
                    }
                    _ => {}
                })
                .on_tray_icon_event(|tray, event| {
                    if let TrayIconEvent::Click {
                        button: MouseButton::Left,
                        button_state: MouseButtonState::Up,
                        ..
                    } = event
                    {
                        show_and_focus_main(tray.app_handle());
                    }
                });

            if let Some(ic) = app.default_window_icon().cloned() {
                tray_builder = tray_builder.icon(ic);
            }
            let _tray = tray_builder.build(app)?;

            spawn_or_attach_engine(handle, Arc::clone(&state_for_setup), false);
            Ok(())
        })
        .on_window_event(move |window, event| {
            if let WindowEvent::CloseRequested { api, .. } = event {
                if !state_for_win.quitting.load(Ordering::Relaxed) {
                    // Close button hides to system tray so voice & tasks remain ready
                    api.prevent_close();
                    let _ = window.hide();
                }
            }
        })
        .run(tauri::generate_context!())
        .expect("error while running Atlas desktop shell");
}
