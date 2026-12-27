#[repr(C)]
#[derive(Clone)]
pub struct Region {
    pub x: i32,
    pub y: i32,
    pub width: i32,
    pub height: i32,
    pub index: usize,
}

pub enum Command {
    Show,
    Hide,
    Resize { width: i32, height: i32 },
    SetRegions(Vec<Region>),
    StartRegionSelect,
    StopRegionSelect,
    /// Name of the wl_output Fuwari's window is on, as Qt reports it
    /// ("DP-1", "HDMI-A-1", ...). Without this the crate cannot tell which
    /// monitor's geometry to report on a multi-output session.
    SetOutputName(String),
    StartDrag {
        x: i32,
        y: i32,
        width: i32,
        height: i32,
        grab_x: i32,
        grab_y: i32,
    },
    /// Appearance of the drag ghost. Lengths are in compositor logical pixels,
    /// so the caller scales them before sending.
    SetDragStyle {
        rgb: u32,
        border: i32,
        radius: i32,
        fill_pct: i32,
    },
    StopDrag,
    /// Outline every region so box placement can be checked against the glyphs
    /// underneath. Development aid: the overlay draws nothing when this is off.
    /// rgb is 0x00RRGGBB.
    SetDebugBoxes { on: bool, rgb: u32 },
    /// Premultiplied ARGB8888 patch to paint over the hovered token, in
    /// surface-local logical pixels. The caller has already masked it to the
    /// glyph shape, so most of it is transparent.
    SetHighlight { x: i32, y: i32, width: i32, height: i32, data: Vec<u8> },
    ClearHighlight,
    /// Cover the output with a still picture of itself and take the pointer and
    /// keyboard from whatever is underneath. `data` is tightly packed RGB888 in
    /// physical pixels and must be a capture of the whole output.
    Freeze { width: u32, height: u32, data: Vec<u8> },
    Unfreeze,
    /// While held, clicking the frozen screen does not close it.
    HoldFreeze(bool),
    Shutdown,
}

pub enum Event {
    Ready,
    HoverEnter(usize),
    HoverExit,
    Click(usize),
    RegionSelected(String),
    /// "x,y" on commit, or the literal "cancel" if the user aborted.
    DragFinished(String),
    /// The user clicked an empty part of the frozen screen, so it is gone.
    Unfrozen,
    Error(String),
}
