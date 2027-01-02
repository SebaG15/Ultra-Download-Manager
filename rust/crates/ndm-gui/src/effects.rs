//! Adaptive transparency / vibrancy (Obsidian Blue) via `window-vibrancy` 0.9.
//!
//! - macOS 26+: `apply_liquid_glass`; macOS < 26: `NSVisualEffectMaterial`.
//!   The window uses `macOSPrivateApi: true` (see tauri.conf.json); outside the
//!   Mac App Store this is fine, inside the App Store it is not accepted.
//! - Windows: Mica (Windows 11), then Acrylic, then Blur; solid fallback when
//!   every effect fails or the OS is old.
//! - Linux: `apply_wayland_blur` only on Wayland compositors with
//!   `ext-background-effect-v1` (for example KDE Plasma 6.8+). X11, Xfce, GPUs
//!   without support (legacy Intel / Nvidia), systems with <= 4 GiB RAM or
//!   "Ligero" mode create an opaque window with the solid obsidian surface
//!   `#111318` and no native transparency, so the window never renders black.
//!
//! The frontend receives `effects_active` and keeps the surface opaque when the
//! native effect is not available, so text contrast is always guaranteed.

use ndm_core::settings::VisualEffects;
use tauri::WebviewWindow;

/// Lightweight hardware check used by the Linux/X11 fallback.
pub fn low_memory() -> bool {
    ndm_core::auto_tune::detect().total_ram_mb <= 4096
}

/// DRM vendor IDs (for example `0x8086` Intel, `0x10de` Nvidia) of the GPUs
/// exposed by the kernel. Empty on systems without DRM information.
#[cfg(target_os = "linux")]
fn drm_vendors() -> Vec<String> {
    let mut vendors = Vec::new();
    if let Ok(cards) = std::fs::read_dir("/sys/class/drm") {
        for card in cards.flatten() {
            let name = card.file_name().to_string_lossy().to_string();
            if !name.starts_with("card") || name.contains('-') {
                continue;
            }
            let vendor = card.path().join("device/vendor");
            if let Ok(value) = std::fs::read_to_string(vendor) {
                vendors.push(value.trim().to_ascii_lowercase());
            }
        }
    }
    vendors
}

/// Legacy Intel (Bay Trail / Bay Trail-D like the Celeron N2805) and Nvidia
/// X11 drivers render blank or black WebKitGTK windows with DMA-BUF and
/// compositing enabled.
#[cfg(target_os = "linux")]
fn legacy_gpu() -> bool {
    drm_vendors()
        .iter()
        .any(|vendor| vendor == "0x8086" || vendor == "0x10de")
}

/// True when the session can carry native translucency at all.
#[allow(dead_code)]
pub fn platform_capable() -> bool {
    #[cfg(target_os = "linux")]
    {
        let wayland = std::env::var_os("WAYLAND_DISPLAY").is_some();
        wayland && !low_memory() && !legacy_gpu()
    }
    #[cfg(any(target_os = "windows", target_os = "macos"))]
    {
        !low_memory()
    }
    #[cfg(not(any(target_os = "linux", target_os = "windows", target_os = "macos")))]
    {
        false
    }
}

/// Decides, before the window is created, whether it may use a transparent
/// surface. On Linux only Wayland without low RAM or legacy GPU qualifies;
/// X11 always gets an opaque solid window (`#111318`).
pub fn should_use_transparent_window(mode: VisualEffects) -> bool {
    if mode == VisualEffects::Light || low_memory() {
        return false;
    }
    #[cfg(target_os = "linux")]
    {
        platform_capable()
    }
    #[cfg(not(target_os = "linux"))]
    {
        true
    }
}

/// Forces the solid obsidian surface ([`OPAQUE_BACKGROUND`]) when no native
/// translucent effect is active. Keeps the window visually opaque even on
/// compositors that created it with an ARGB visual.
pub const OPAQUE_BACKGROUND: tauri::window::Color = tauri::window::Color(17, 19, 24, 255);

pub fn apply_solid_background(window: &WebviewWindow, effects_active: bool) {
    if !effects_active {
        let _ = window.set_background_color(Some(OPAQUE_BACKGROUND));
    }
}

#[cfg(target_os = "macos")]
fn macos_major_version() -> u32 {
    let output = std::process::Command::new("sw_vers")
        .arg("-productVersion")
        .output();
    if let Ok(output) = output {
        if output.status.success() {
            let raw = String::from_utf8_lossy(&output.stdout);
            if let Some(major) = raw
                .trim()
                .split('.')
                .next()
                .and_then(|v| v.parse::<u32>().ok())
            {
                return major;
            }
        }
    }
    0
}

fn clear_all(window: &WebviewWindow) {
    #[cfg(target_os = "windows")]
    {
        let _ = window_vibrancy::clear_mica(window.clone());
        let _ = window_vibrancy::clear_acrylic(window.clone());
        let _ = window_vibrancy::clear_blur(window.clone());
    }
    #[cfg(target_os = "macos")]
    {
        let _ = window_vibrancy::clear_liquid_glass(window.clone());
        let _ = window_vibrancy::clear_vibrancy(window.clone());
    }
    #[cfg(target_os = "linux")]
    {
        let _ = window_vibrancy::clear_wayland_blur(window.clone());
    }
    #[cfg(not(any(target_os = "linux", target_os = "windows", target_os = "macos")))]
    {
        let _ = window;
    }
}

#[cfg(target_os = "linux")]
fn rounded_rect(window: &WebviewWindow) -> Option<window_vibrancy::RoundedRect> {
    let size = window.outer_size().ok()?;
    Some(window_vibrancy::RoundedRect {
        width: size.width,
        height: size.height,
        radius: 14,
    })
}

/// Applies the effect requested by `mode`. Returns `true` only when a native
/// translucent effect is active, so the UI can choose translucent or opaque.
pub fn apply(window: &WebviewWindow, mode: VisualEffects, dark: bool) -> bool {
    #[cfg(target_os = "linux")]
    let _ = dark;
    clear_all(window);
    if mode == VisualEffects::Light {
        apply_solid_background(window, false);
        return false;
    }
    #[cfg(target_os = "linux")]
    {
        if std::env::var_os("WAYLAND_DISPLAY").is_none() || low_memory() || legacy_gpu() {
            apply_solid_background(window, false);
            return false;
        }
        // Compositors without ext-background-effect-v1 return an error here.
        let rect = rounded_rect(window);
        let active = window_vibrancy::apply_wayland_blur(window.clone(), rect).is_ok();
        apply_solid_background(window, active);
        active
    }
    #[cfg(target_os = "windows")]
    {
        if low_memory() {
            apply_solid_background(window, false);
            return false;
        }
        if window_vibrancy::apply_mica(window.clone(), Some(dark)).is_ok() {
            return true;
        }
        let tint = if dark {
            (18, 19, 24, 205)
        } else {
            (249, 249, 255, 215)
        };
        if window_vibrancy::apply_acrylic(window.clone(), Some(tint)).is_ok() {
            return true;
        }
        let active = window_vibrancy::apply_blur(window.clone(), Some(tint)).is_ok();
        apply_solid_background(window, active);
        active
    }
    #[cfg(target_os = "macos")]
    {
        if low_memory() {
            apply_solid_background(window, false);
            return false;
        }
        if macos_major_version() >= 26 {
            let options = window_vibrancy::LiquidGlassOptions::new(
                window_vibrancy::NSGlassEffectViewStyle::Regular,
            )
            .radius(14.0);
            if window_vibrancy::apply_liquid_glass(window.clone(), options).is_ok() {
                return true;
            }
        }
        let active = window_vibrancy::apply_vibrancy(
            window.clone(),
            window_vibrancy::NSVisualEffectMaterial::UnderWindowBackground,
            Some(window_vibrancy::NSVisualEffectState::Active),
            Some(14.0),
        )
        .is_ok();
        apply_solid_background(window, active);
        active
    }
    #[cfg(not(any(target_os = "linux", target_os = "windows", target_os = "macos")))]
    {
        let _ = (window, dark);
        apply_solid_background(window, false);
        false
    }
}

fn env_set_if_absent(name: &str, value: &str) {
    if std::env::var_os(name).is_none() {
        std::env::set_var(name, value);
    }
}

/// Linux (old Intel/Nvidia, X11, low RAM) WebKitGTK workarounds. Must run
/// BEFORE GTK and WebKitGTK are initialised. Any value the user already set in
/// the environment is always respected.
pub fn linux_dmabuf_quirk() {
    #[cfg(target_os = "linux")]
    {
        let has_display = std::env::var_os("DISPLAY").is_some();
        let wayland = std::env::var_os("WAYLAND_DISPLAY").is_some();
        let x11_session = has_display && !wayland;
        let intel_or_nvidia = legacy_gpu();
        let intel = drm_vendors().iter().any(|vendor| vendor == "0x8086");
        if x11_session || intel_or_nvidia || low_memory() {
            env_set_if_absent("WEBKIT_DISABLE_DMABUF_RENDERER", "1");
        }
        // Old Intel GPUs and X11 sessions without a compositor render black
        // WebKitGTK windows when WebKit's compositing mode is active.
        if x11_session || intel || low_memory() {
            env_set_if_absent("WEBKIT_DISABLE_COMPOSITING_MODE", "1");
        }
    }
}
