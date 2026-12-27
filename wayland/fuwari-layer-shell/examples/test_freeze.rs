// Throwaway harness: freezes the screen after a countdown, to check that a
// game lets go of the mouse. No Python and no OCR involved.
//
//     cargo run --release --example test_freeze        5 second countdown
//     cargo run --release --example test_freeze 10     10 seconds
//
// The box in the middle stands in for a word. Hovering it fills it in and
// clicking it does nothing; clicking anywhere else closes the frozen screen.

use fuwari_layer_shell::event_loop;
use fuwari_layer_shell::types::{Command, Event, Region};
use std::sync::atomic::Ordering;
use std::time::Duration;

fn main() {
    let wait = std::env::args().nth(1).and_then(|s| s.parse().ok()).unwrap_or(5u64);
    let (cmd_tx, evt_rx, screen) = event_loop::start();

    for left in (1..=wait).rev() {
        println!(">> Switch to the game. Freezing in {left}...");
        std::thread::sleep(Duration::from_secs(1));
    }

    let (x, y) = (screen.x.load(Ordering::Relaxed), screen.y.load(Ordering::Relaxed));
    let (w, h) = (
        screen.width.load(Ordering::Relaxed) as i32,
        screen.height.load(Ordering::Relaxed) as i32,
    );
    println!(">> Screen is {w}x{h} at {x},{y}");

    let shot = grim_rs::Grim::new()
        .and_then(|mut g| g.capture_region(grim_rs::Region::new(x, y, w, h)));
    let (iw, ih, rgb) = match shot {
        Ok(r) => {
            let (iw, ih) = (r.width(), r.height());
            let rgb = r.into_data().chunks_exact(4).flat_map(|p| [p[0], p[1], p[2]]).collect();
            (iw, ih, rgb)
        }
        // KDE and GNOME have no wlr-screencopy; Fuwari uses the portal there.
        // The picture does not matter for this test, so make one up.
        Err(e) => {
            println!(">> No direct capture here ({e}); showing a test pattern instead.");
            let mut rgb = Vec::with_capacity((w * h * 3) as usize);
            for py in 0..h {
                for px in 0..w {
                    let v = if (px / 80 + py / 80) % 2 == 0 { 40 } else { 60 };
                    rgb.extend_from_slice(&[v, v, v + 20]);
                }
            }
            (w as u32, h as u32, rgb)
        }
    };
    cmd_tx.send(Command::Freeze { width: iw, height: ih, data: rgb }).ok();
    cmd_tx.send(Command::SetDebugBoxes { on: true, rgb: 0x00FF00 }).ok();
    cmd_tx
        .send(Command::SetRegions(vec![Region {
            x: w / 2 - 150, y: h / 2 - 50, width: 300, height: 100, index: 0,
        }]))
        .ok();
    println!(">> Frozen. Move onto the green box, then click outside it to close.");

    loop {
        match evt_rx.recv_timeout(Duration::from_secs(60)) {
            Ok(Event::HoverEnter(_)) => {
                println!(">> On the box. The cursor is free.");
                cmd_tx
                    .send(Command::SetHighlight {
                        x: w / 2 - 150, y: h / 2 - 50, width: 300, height: 100,
                        data: [0u8, 200, 0, 255].repeat(300 * 100),
                    })
                    .ok();
            }
            Ok(Event::HoverExit) => {
                println!(">> Off the box.");
                cmd_tx.send(Command::ClearHighlight).ok();
            }
            Ok(Event::Unfrozen) => {
                println!(">> Closed by your click.");
                break;
            }
            Ok(_) => {}
            // So a pointer that never comes free cannot leave you stuck.
            Err(_) => {
                println!(">> Nothing happened for 60 seconds, closing.");
                cmd_tx.send(Command::Unfreeze).ok();
                break;
            }
        }
    }
    std::thread::sleep(Duration::from_millis(300));
    cmd_tx.send(Command::Shutdown).ok();
    std::thread::sleep(Duration::from_millis(200));
}
