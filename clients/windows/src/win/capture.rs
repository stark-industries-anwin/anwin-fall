//! Windows.Graphics.Capture. Full screen (the default): one capture item for
//! the chosen monitor. Private mode (opt-in): one item per top-level window of
//! the bound app instance, composited on black; no window means no frame,
//! and a failed window capture means no frame (never a fallback to the
//! monitor). D3D11 staging readback, then JPEG through WIC.
//!
//! Capture sessions stay open between frames, so Windows keeps its yellow
//! capture border around what is being shared for the whole run: the
//! system's own live indicator, next to the client's disclosure line.

use std::collections::{HashMap, hash_map::Entry};
use std::ffi::c_void;
use std::time::{Duration, Instant};

use freefall_client_core::backend::{Capture, Frame};
use freefall_client_core::privacy::{CapturePlan, TargetBinding, WindowInfo, black_out};
use freefall_client_core::protocol::DisplayInfo;
use windows::Graphics::Capture::{Direct3D11CaptureFramePool, GraphicsCaptureItem, GraphicsCaptureSession};
use windows::Graphics::DirectX::Direct3D11::IDirect3DDevice;
use windows::Graphics::DirectX::DirectXPixelFormat;
use windows::Graphics::SizeInt32;
use windows::Win32::Foundation::{HMODULE, HWND, LPARAM, RECT};
use windows::Win32::Graphics::Direct3D::D3D_DRIVER_TYPE_HARDWARE;
use windows::Win32::Graphics::Direct3D11::{
    D3D11_CPU_ACCESS_READ, D3D11_CREATE_DEVICE_BGRA_SUPPORT, D3D11_MAP_READ, D3D11_MAPPED_SUBRESOURCE,
    D3D11_SDK_VERSION, D3D11_TEXTURE2D_DESC, D3D11_USAGE_STAGING, D3D11CreateDevice, ID3D11Device, ID3D11DeviceContext,
    ID3D11Multithread, ID3D11Texture2D,
};
use windows::Win32::Graphics::Dwm::{DWMWA_EXTENDED_FRAME_BOUNDS, DwmGetWindowAttribute};
use windows::Win32::Graphics::Dxgi::IDXGIDevice;
use windows::Win32::Graphics::Gdi::{
    BI_RGB, BITMAPINFO, BITMAPINFOHEADER, BitBlt, CAPTUREBLT, CreateCompatibleDC, CreateDIBSection, DIB_RGB_COLORS,
    DeleteDC, DeleteObject, EnumDisplayMonitors, GdiFlush, GetDC, GetMonitorInfoW, HBITMAP, HDC, HGDIOBJ, HMONITOR,
    MONITORINFO, ReleaseDC, SRCCOPY, SelectObject,
};
use windows::Win32::Storage::Xps::{PRINT_WINDOW_FLAGS, PrintWindow};
use windows::Win32::System::RemoteDesktop::ProcessIdToSessionId;
use windows::Win32::System::Threading::GetCurrentProcessId;
use windows::Win32::System::WinRT::Direct3D11::{CreateDirect3D11DeviceFromDXGIDevice, IDirect3DDxgiInterfaceAccess};
use windows::Win32::System::WinRT::Graphics::Capture::IGraphicsCaptureItemInterop;
use windows::Win32::UI::WindowsAndMessaging::{GetWindowRect, MONITORINFOF_PRIMARY};
use windows::core::{BOOL, Interface};

use super::jpeg::Jpeg;
use super::probe;
use crate::frame::{self, Bgra, Layer};
use crate::winlist;

const FORMAT: DirectXPixelFormat = DirectXPixelFormat::B8G8R8A8UIntNormalized;
const FIRST_FRAME_WAIT: Duration = Duration::from_secs(2);

fn err(what: &'static str) -> impl Fn(windows::core::Error) -> String {
    move |e| format!("capture: {what}: {e}")
}

struct D3d {
    device: ID3D11Device,
    context: ID3D11DeviceContext,
    winrt: IDirect3DDevice,
}

impl D3d {
    fn new() -> Result<D3d, String> {
        let mut device: Option<ID3D11Device> = None;
        let mut context: Option<ID3D11DeviceContext> = None;
        // SAFETY: out pointers are valid for the call.
        unsafe {
            D3D11CreateDevice(
                None,
                D3D_DRIVER_TYPE_HARDWARE,
                HMODULE::default(),
                D3D11_CREATE_DEVICE_BGRA_SUPPORT,
                None,
                D3D11_SDK_VERSION,
                Some(&mut device),
                None,
                Some(&mut context),
            )
        }
        .map_err(err("D3D11 device"))?;
        let device = device.ok_or("capture: no D3D11 device")?;
        let context = context.ok_or("capture: no D3D11 context")?;
        // The frame pools are free-threaded: Windows uses this device from its
        // capture thread while ours copies and maps on the immediate context.
        // The immediate context is not thread-safe on its own.
        let guard: ID3D11Multithread = context.cast().map_err(err("D3D11 multithread"))?;
        // SAFETY: a valid context; the call only sets a flag.
        let _ = unsafe { guard.SetMultithreadProtected(true) };
        let dxgi: IDXGIDevice = device.cast().map_err(err("DXGI device"))?;
        // SAFETY: a valid DXGI device.
        let winrt: IDirect3DDevice = unsafe { CreateDirect3D11DeviceFromDXGIDevice(&dxgi) }
            .and_then(|i| i.cast())
            .map_err(err("WinRT device"))?;
        Ok(D3d { device, context, winrt })
    }

    fn read(&self, texture: &ID3D11Texture2D, size: SizeInt32) -> Result<Bgra, String> {
        let mut desc = D3D11_TEXTURE2D_DESC::default();
        // SAFETY: valid out pointer; the staging texture is created, copied,
        // mapped and unmapped on this thread, and read only while mapped.
        unsafe {
            texture.GetDesc(&mut desc);
            desc.Usage = D3D11_USAGE_STAGING;
            desc.BindFlags = 0;
            desc.CPUAccessFlags = D3D11_CPU_ACCESS_READ.0 as u32;
            desc.MiscFlags = 0;
            let mut staging: Option<ID3D11Texture2D> = None;
            self.device
                .CreateTexture2D(&desc, None, Some(&mut staging))
                .map_err(err("staging texture"))?;
            let staging = staging.ok_or("capture: no staging texture")?;
            self.context.CopyResource(&staging, texture);
            let mut mapped = D3D11_MAPPED_SUBRESOURCE::default();
            self.context
                .Map(&staging, 0, D3D11_MAP_READ, 0, Some(&mut mapped))
                .map_err(err("map"))?;
            let w = (size.Width.max(1) as u32).min(desc.Width);
            let h = (size.Height.max(1) as u32).min(desc.Height);
            let pitch = mapped.RowPitch as usize;
            let row = w as usize * 4;
            // D3D11 guarantees `pitch` bytes per row except the last, which
            // may end right after its pixels: never claim more than that.
            let img = if mapped.pData.is_null() || h == 0 || row == 0 || pitch < row {
                Err("capture: short texture readback".into())
            } else {
                let len = pitch * (h as usize - 1) + row;
                let bytes = std::slice::from_raw_parts(mapped.pData as *const u8, len);
                Bgra::from_rows(w, h, pitch, bytes)
            };
            self.context.Unmap(&staging, 0);
            img
        }
    }
}

/// One open capture: an item (monitor or window), its frame pool and session,
/// and the last frame (Windows only sends a frame when something changed).
struct Stream {
    pool: Direct3D11CaptureFramePool,
    session: GraphicsCaptureSession,
    size: SizeInt32,
    last: Option<Bgra>,
}

impl Stream {
    fn open(d3d: &D3d, item: GraphicsCaptureItem) -> Result<Stream, String> {
        let size = item.Size().map_err(err("item size"))?;
        let pool =
            Direct3D11CaptureFramePool::CreateFreeThreaded(&d3d.winrt, FORMAT, 2, size).map_err(err("frame pool"))?;
        let session = pool.CreateCaptureSession(&item).map_err(err("session"))?;
        session.StartCapture().map_err(err("start"))?;
        Ok(Stream {
            pool,
            session,
            size,
            last: None,
        })
    }

    /// The newest frame: drain what Windows queued, keep the last, read it
    /// back. Waits for the first frame; later, an unchanged screen reuses the
    /// previous one.
    fn latest(&mut self, d3d: &D3d) -> Result<&Bgra, String> {
        let deadline = Instant::now()
            + if self.last.is_none() {
                FIRST_FRAME_WAIT
            } else {
                Duration::ZERO
            };
        loop {
            let mut newest = None;
            while let Ok(f) = self.pool.TryGetNextFrame() {
                if let Some(old) = newest.replace(f) {
                    let _ = old.Close();
                }
            }
            if let Some(f) = newest {
                let content = f.ContentSize().map_err(err("content size"))?;
                if !frame::has_pixels(content.Width, content.Height) {
                    // A minimized or mid-resize window sends an empty frame:
                    // skip it (Recreate would fail with E_INVALIDARG) and keep
                    // the last frame, as for an unchanged screen.
                    let _ = f.Close();
                } else {
                    let surface = f.Surface().map_err(err("surface"))?;
                    let access: IDirect3DDxgiInterfaceAccess = surface.cast().map_err(err("surface access"))?;
                    // SAFETY: the surface wraps a D3D11 texture on our device.
                    let texture: ID3D11Texture2D = unsafe { access.GetInterface() }.map_err(err("texture"))?;
                    let img = d3d.read(&texture, content);
                    let _ = f.Close();
                    if content.Width != self.size.Width || content.Height != self.size.Height {
                        // The window or monitor changed size: new buffers for the next frames.
                        self.pool
                            .Recreate(&d3d.winrt, FORMAT, 2, content)
                            .map_err(err("recreate"))?;
                        self.size = content;
                    }
                    self.last = Some(img?);
                }
            }
            if self.last.is_some() || Instant::now() >= deadline {
                break;
            }
            std::thread::sleep(Duration::from_millis(10));
        }
        self.last
            .as_ref()
            .ok_or_else(|| "capture: Windows.Graphics.Capture sent no frame".into())
    }
}

impl Drop for Stream {
    fn drop(&mut self) {
        let _ = self.session.Close();
        let _ = self.pool.Close();
    }
}

#[derive(Clone, Copy, PartialEq, Eq)]
struct Monitor {
    handle: HMONITOR,
    /// `[left, top, right, bottom]`, physical pixels.
    rect: [i32; 4],
}

unsafe extern "system" fn collect_monitor(m: HMONITOR, _: HDC, _: *mut RECT, lparam: LPARAM) -> BOOL {
    // SAFETY: lparam is the &mut Vec<(HMONITOR, bool, RECT)> passed below.
    let out = unsafe { &mut *(lparam.0 as *mut Vec<(HMONITOR, bool, RECT)>) };
    let mut info = MONITORINFO {
        cbSize: size_of::<MONITORINFO>() as u32,
        ..Default::default()
    };
    // SAFETY: valid monitor handle from the enumeration and a sized struct.
    if unsafe { GetMonitorInfoW(m, &mut info) }.as_bool() {
        out.push((m, info.dwFlags & MONITORINFOF_PRIMARY != 0, info.rcMonitor));
    }
    BOOL(1)
}

/// Monitors, the primary first: display 1 is the primary monitor.
fn monitors() -> Vec<Monitor> {
    let mut found: Vec<(HMONITOR, bool, RECT)> = Vec::new();
    // SAFETY: the callback only pushes into `found`, which outlives the call.
    let _ = unsafe { EnumDisplayMonitors(None, None, Some(collect_monitor), LPARAM(&mut found as *mut _ as isize)) };
    found.sort_by_key(|(_, primary, r)| (!primary, r.left, r.top));
    found
        .into_iter()
        .map(|(handle, _, r)| Monitor {
            handle,
            rect: [r.left, r.top, r.right, r.bottom],
        })
        .collect()
}

struct ScreenDc(Option<HWND>, HDC);

impl Drop for ScreenDc {
    fn drop(&mut self) {
        // SAFETY: DC came from GetDC(self.0) and is released once.
        unsafe {
            let _ = ReleaseDC(self.0, self.1);
        }
    }
}

struct MemDc(HDC);

impl Drop for MemDc {
    fn drop(&mut self) {
        // SAFETY: DC came from CreateCompatibleDC and is deleted once.
        unsafe {
            let _ = DeleteDC(self.0);
        }
    }
}

struct DibSection {
    dc: HDC,
    bitmap: HBITMAP,
    prev: HGDIOBJ,
    bits: *const u8,
    len: usize,
}

impl DibSection {
    fn new(ref_dc: HDC, mem_dc: HDC, width: u32, height: u32) -> Result<DibSection, String> {
        let bmi = BITMAPINFO {
            bmiHeader: BITMAPINFOHEADER {
                biSize: size_of::<BITMAPINFOHEADER>() as u32,
                biWidth: width as i32,
                // Negative height produces top-down BGRA rows matching Bgra.
                biHeight: -(height as i32),
                biPlanes: 1,
                biBitCount: 32,
                biCompression: BI_RGB.0,
                ..Default::default()
            },
            ..Default::default()
        };
        let mut bits: *mut c_void = std::ptr::null_mut();
        // SAFETY: valid out pointer and BITMAPINFO header; DIB stays owned by this guard.
        let bitmap = unsafe { CreateDIBSection(Some(ref_dc), &bmi, DIB_RGB_COLORS, &mut bits, None, 0) }
            .map_err(err("GDI DIB"))?;
        if bits.is_null() {
            // SAFETY: bitmap is valid and not selected into any DC yet.
            unsafe {
                let _ = DeleteObject(bitmap.into());
            }
            return Err("capture: GDI DIB returned null pixels".into());
        }
        // SAFETY: bitmap and mem_dc are valid; previous object is restored on drop.
        let prev = unsafe { SelectObject(mem_dc, bitmap.into()) };
        if prev.is_invalid() {
            unsafe {
                let _ = DeleteObject(bitmap.into());
            }
            return Err("capture: GDI SelectObject failed".into());
        }
        Ok(DibSection {
            dc: mem_dc,
            bitmap,
            prev,
            bits: bits as *const u8,
            len: width as usize * height as usize * 4,
        })
    }

    fn into_bgra(self, width: u32, height: u32) -> Bgra {
        // SAFETY: GdiFlush completes pending GDI writes before reading the DIB slice.
        let mut data = unsafe {
            let _ = GdiFlush();
            std::slice::from_raw_parts(self.bits, self.len).to_vec()
        };
        for px in data.chunks_exact_mut(4) {
            px[3] = 255;
        }
        Bgra { width, height, data }
    }
}

impl Drop for DibSection {
    fn drop(&mut self) {
        // SAFETY: restore previous GDI object before deleting the DIB section.
        unsafe {
            let _ = SelectObject(self.dc, self.prev);
            let _ = DeleteObject(self.bitmap.into());
        }
    }
}

struct GdiCanvas {
    // Field drop order matters: dib selects out before mem DC deletes, then screen DC releases.
    dib: DibSection,
    mem: MemDc,
    screen: ScreenDc,
}

impl GdiCanvas {
    fn new(width: u32, height: u32) -> Result<GdiCanvas, String> {
        // SAFETY: GetDC(None) acquires the virtual screen DC; RAII guards release all handles.
        let screen_dc = unsafe { GetDC(None) };
        if screen_dc.is_invalid() {
            return Err("capture: GDI GetDC failed".into());
        }
        let screen = ScreenDc(None, screen_dc);
        let mem_dc = unsafe { CreateCompatibleDC(Some(screen.1)) };
        if mem_dc.is_invalid() {
            return Err("capture: GDI CreateCompatibleDC failed".into());
        }
        let mem = MemDc(mem_dc);
        let dib = DibSection::new(screen.1, mem.0, width, height)?;
        Ok(GdiCanvas { dib, mem, screen })
    }
}

fn gdi_monitor(m: Monitor) -> Result<(Bgra, [i32; 4]), String> {
    let width = (m.rect[2] - m.rect[0]).max(1) as u32;
    let height = (m.rect[3] - m.rect[1]).max(1) as u32;
    let canvas = GdiCanvas::new(width, height)?;
    // SAFETY: canvas.mem.0 holds the top-down DIB; BitBlt copies monitor pixels at m.rect origin.
    unsafe {
        BitBlt(
            canvas.mem.0,
            0,
            0,
            width as i32,
            height as i32,
            Some(canvas.screen.1),
            m.rect[0],
            m.rect[1],
            SRCCOPY | CAPTUREBLT,
        )
    }
    .map_err(err("GDI BitBlt"))?;
    Ok((canvas.dib.into_bgra(width, height), m.rect))
}

fn gdi_window(hwnd: isize) -> Result<Bgra, String> {
    let h = probe::hwnd(hwnd);
    let mut wr = RECT::default();
    // SAFETY: wr is a valid out pointer for GetWindowRect.
    unsafe { GetWindowRect(h, &mut wr) }.map_err(err("GDI GetWindowRect"))?;
    let width = (wr.right - wr.left).max(1) as u32;
    let height = (wr.bottom - wr.top).max(1) as u32;
    let canvas = GdiCanvas::new(width, height)?;
    // PW_RENDERFULLCONTENT (2) renders D3D/DirectComposition content; fall back to 0 on older windows.
    // SAFETY: h and canvas.mem.0 are valid handles for PrintWindow.
    let ok = unsafe {
        PrintWindow(h, canvas.mem.0, PRINT_WINDOW_FLAGS(2)).as_bool()
            || PrintWindow(h, canvas.mem.0, PRINT_WINDOW_FLAGS(0)).as_bool()
    };
    if !ok {
        return Err("capture: GDI PrintWindow failed".into());
    }
    let img = canvas.dib.into_bgra(width, height);
    let mut ext = RECT::default();
    // Crop invisible DWM shadow border when DWMWA_EXTENDED_FRAME_BOUNDS is narrower than GetWindowRect.
    // SAFETY: ext is a valid RECT out pointer.
    let has_ext = unsafe {
        DwmGetWindowAttribute(
            h,
            DWMWA_EXTENDED_FRAME_BOUNDS,
            &mut ext as *mut RECT as *mut c_void,
            size_of::<RECT>() as u32,
        )
    }
    .is_ok();
    if has_ext
        && ext.right > ext.left
        && ext.bottom > ext.top
        && ext.left >= wr.left
        && ext.top >= wr.top
        && ext.right <= wr.right
        && ext.bottom <= wr.bottom
    {
        return frame::crop(
            &img,
            [wr.left as f64, wr.top as f64],
            [
                ext.left as f64,
                ext.top as f64,
                (ext.right - ext.left) as f64,
                (ext.bottom - ext.top) as f64,
            ],
        );
    }
    Ok(img)
}

enum Backend {
    Wgc {
        d3d: D3d,
        /// Open streams: monitors keyed by -(display id), windows by HWND.
        streams: HashMap<isize, Stream>,
    },
    Gdi,
}

pub struct WinCapture {
    backend: Backend,
    jpeg: Jpeg,
    monitors: Vec<Monitor>,
    /// Private mode: the bound app instance. None: full screen only.
    target: Option<TargetBinding>,
}

impl WinCapture {
    pub fn new(target: Option<TargetBinding>) -> Result<WinCapture, String> {
        let mut session = 0u32;
        // SAFETY: a plain out-parameter call on this process's own id.
        let session = unsafe { ProcessIdToSessionId(GetCurrentProcessId(), &mut session) }
            .ok()
            .map(|_| session);
        if session == Some(0) {
            return Err(frame::capture_unavailable(session, Ok(false)).unwrap());
        }
        let monitors = monitors();
        if monitors.is_empty() {
            return Err("capture: no monitor".into());
        }
        let supported =
            GraphicsCaptureSession::IsSupported().map_err(|e| format!("{} ({:#010x})", e.message(), e.code().0));
        // Windows.Graphics.Capture needs Windows 10 1903+ (IGraphicsCaptureItemInterop);
        // older Windows 10 builds (e.g. 1809 / 17763) and sessions without WGC fall back to GDI.
        let backend = match supported {
            Ok(true) => match (D3d::new(), Self::interop()) {
                (Ok(d3d), Ok(_)) => Backend::Wgc {
                    d3d,
                    streams: HashMap::new(),
                },
                _ => Backend::Gdi,
            },
            _ => Backend::Gdi,
        };
        Ok(WinCapture {
            backend,
            jpeg: Jpeg::new()?,
            monitors,
            target,
        })
    }

    fn interop() -> Result<IGraphicsCaptureItemInterop, String> {
        windows::core::factory::<GraphicsCaptureItem, IGraphicsCaptureItemInterop>().map_err(err("interop"))
    }

    /// Re-enumerate monitors and drop streams whose layout moved (#748).
    /// The session calls this at the top of every capture cycle, so
    /// bounds, the display list and the frame crop can never disagree
    /// with live window/input coordinates. Cheap (EnumDisplayMonitors
    /// only); a failed enumeration keeps the last known layout.
    fn refresh_layout(&mut self) {
        let fresh = monitors();
        if fresh.is_empty() {
            return;
        }
        if let Backend::Wgc { streams, .. } = &mut self.backend {
            let old_pairs: Vec<(isize, [i32; 4])> =
                self.monitors.iter().map(|m| (m.handle.0 as isize, m.rect)).collect();
            let new_pairs: Vec<(isize, [i32; 4])> = fresh.iter().map(|m| (m.handle.0 as isize, m.rect)).collect();
            for key in winlist::stale_monitor_keys(&old_pairs, &new_pairs) {
                streams.remove(&key);
            }
        }
        self.monitors = fresh;
    }

    fn monitor_frame(&mut self, display: u32) -> Result<(Bgra, [i32; 4]), String> {
        self.refresh_layout();
        let m = *self
            .monitors
            .get(display.wrapping_sub(1) as usize)
            .ok_or("capture: unknown display")?;
        let (d3d, streams) = match &mut self.backend {
            Backend::Wgc { d3d, streams } => (d3d, streams),
            Backend::Gdi => return gdi_monitor(m),
        };
        let key = -(display as isize);
        if let Entry::Vacant(e) = streams.entry(key) {
            // SAFETY: a monitor handle from EnumDisplayMonitors.
            let item: GraphicsCaptureItem =
                unsafe { Self::interop()?.CreateForMonitor(m.handle) }.map_err(err("monitor item"))?;
            e.insert(Stream::open(d3d, item)?);
        }
        let img = streams.get_mut(&key).unwrap().latest(d3d)?.clone();
        Ok((img, m.rect))
    }

    fn window_image(&mut self, hwnd: isize) -> Result<Bgra, String> {
        let (d3d, streams) = match &mut self.backend {
            Backend::Wgc { d3d, streams } => (d3d, streams),
            Backend::Gdi => return gdi_window(hwnd),
        };
        if let Entry::Vacant(e) = streams.entry(hwnd) {
            // SAFETY: a top-level window handle of the bound target, checked by the caller.
            let item: GraphicsCaptureItem =
                unsafe { Self::interop()?.CreateForWindow(probe::hwnd(hwnd)) }.map_err(err("window item"))?;
            e.insert(Stream::open(d3d, item)?);
        }
        Ok(streams.get_mut(&hwnd).unwrap().latest(d3d)?.clone())
    }

    fn encode(&self, img: Bgra, owner: Option<TargetBinding>) -> Result<Frame, String> {
        let img = frame::fit(img, frame::MAX_EDGE);
        Ok(Frame {
            jpeg: self.jpeg.encode(&img)?,
            width: img.width,
            height: img.height,
            owner,
        })
    }
}

fn intersect(a: [f64; 4], b: [f64; 4]) -> Option<[f64; 4]> {
    let x1 = a[0].max(b[0]);
    let y1 = a[1].max(b[1]);
    let x2 = (a[0] + a[2]).min(b[0] + b[2]);
    let y2 = (a[1] + a[3]).min(b[1] + b[3]);
    (x2 > x1 && y2 > y1).then_some([x1, y1, x2 - x1, y2 - y1])
}

impl Capture for WinCapture {
    fn refresh(&mut self) {
        self.refresh_layout();
    }

    fn displays(&self) -> Vec<DisplayInfo> {
        // Per-monitor DPI aware: points are physical pixels on Windows.
        self.monitors
            .iter()
            .enumerate()
            .map(|(i, m)| DisplayInfo {
                id: i as u32 + 1,
                width_pt: (m.rect[2] - m.rect[0]) as f64,
                height_pt: (m.rect[3] - m.rect[1]) as f64,
                scale: 1.0,
                origin: [m.rect[0] as f64, m.rect[1] as f64],
            })
            .collect()
    }

    fn display_bounds(&self, display: u32) -> Option<[f64; 4]> {
        // Layout is refreshed by the session (refresh()) before this read
        // each capture cycle; never the startup layout (#748).
        let m = self.monitors.get(display.checked_sub(1)? as usize)?;
        Some([
            m.rect[0] as f64,
            m.rect[1] as f64,
            (m.rect[2] - m.rect[0]) as f64,
            (m.rect[3] - m.rect[1]) as f64,
        ])
    }

    fn windows(&self) -> Vec<WindowInfo> {
        probe::windows().into_iter().map(|(_, w)| w).collect()
    }

    fn grab(&mut self, display: u32, plan: &CapturePlan) -> Result<Frame, String> {
        let Some(keep) = &plan.keep else {
            // Full screen: the monitor, cropped to the plan's region.
            let (img, rect) = self.monitor_frame(display)?;
            let mut img = frame::crop(&img, [rect[0] as f64, rect[1] as f64], plan.region)?;
            let hide = plan.hidden_after_grab(probe::password_manager_windows);
            black_out(&mut img.data, img.width, img.height, 4, plan.region, &hide);
            return self.encode(img, None);
        };
        // Private mode: only the bound instance's own windows, each from its
        // own capture item. Anything missing fails closed.
        let target = self.target.ok_or("capture: Private mode without a bound target")?;
        let windows = probe::windows();
        let order = winlist::paint_order(&windows, target);
        let mut wanted: Vec<(isize, [f64; 4], [f64; 4])> = Vec::new();
        for (hwnd, rect) in order {
            // The app the window belongs to (a Store app frame: the app, not the frame host).
            let (pid, _) = probe::owner_of(probe::hwnd(hwnd));
            if pid != target.pid || probe::start_time(pid) != Some(target.start_time) {
                return Err("capture: a window changed owner".into());
            }
            for k in keep {
                if let Some(part) = intersect(rect, *k) {
                    wanted.push((hwnd, rect, part));
                }
            }
        }
        if wanted.is_empty() {
            return Err("capture: no window of the target app on screen".into());
        }
        // Close streams of windows that are gone; the monitor streams stay.
        let live: Vec<isize> = wanted.iter().map(|(h, _, _)| *h).collect();
        if let Backend::Wgc { streams, .. } = &mut self.backend {
            streams.retain(|k, _| *k < 0 || live.contains(k));
        }
        let mut images: Vec<(Bgra, [f64; 4], [f64; 4])> = Vec::new();
        for (hwnd, rect, part) in wanted {
            let img = self.window_image(hwnd)?;
            // Checked again after the read: a Store frame can be handed to
            // another app between the check above and the capture. Its pixels
            // are dropped, never composited.
            let (pid, _) = probe::owner_of(probe::hwnd(hwnd));
            if pid != target.pid || probe::start_time(pid) != Some(target.start_time) {
                if let Backend::Wgc { streams, .. } = &mut self.backend {
                    streams.remove(&hwnd);
                }
                continue;
            }
            images.push((img, rect, part));
        }
        if images.is_empty() {
            return Err("capture: no window of the target app on screen".into());
        }
        let layers: Vec<Layer> = images
            .iter()
            .map(|(image, rect, part)| Layer {
                image,
                origin: [rect[0], rect[1]],
                keep: *part,
            })
            .collect();
        let mut img = frame::composite(plan.region, &layers);
        let hide = plan.hidden_after_grab(probe::password_manager_windows);
        black_out(&mut img.data, img.width, img.height, 4, plan.region, &hide);
        self.encode(img, Some(target))
    }

    fn password_manager_windows(&self) -> Vec<[f64; 4]> {
        probe::password_manager_windows()
    }
}
