import QtQuick
import QtQuick.Window
import QtQuick.Controls
import org.kde.layershell 1.0 as LayerShell
import "../ocr"
import "../anki"

Window {
  id: mainWindow
  color: Qt.rgba(palette.window.r, palette.window.g, palette.window.b, 0.9)
  flags: Qt.Window | Qt.WindowStaysOnTopHint | Qt.WindowDoesNotAcceptFocus
  width: mainWindow.baseWidth * (bridge ? bridge.uiScale : 1.0)
  height: mainWindow.baseHeight * (bridge ? bridge.uiScale : 1.0)
  property real baseWidth: bridge ? bridge.mainWidth : 400
  property real baseHeight: bridge ? bridge.mainHeight : 100
  property real s: bridge ? bridge.uiScale : 1.0
  // Mapped from main.py once the startup monitor has been settled. A layer
  // surface binds to one output when it is created and cannot be moved after,
  // so the screen has to be chosen before the surface exists.
  visible: false

  Component.onCompleted: {
    var s = JSON.parse(bridge.get_settings())

    mainWindow.applyLayerShell()
    // Deliberately NOT announcing the output here: the Screen attached
    // property is not valid until the window has been shown, and the window is
    // mapped from main.py, so this would name the wrong monitor. main.py
    // announces it after mapping; onScreenChanged covers every later move.
    console.log(
      "screen:", Screen.name, Screen.width, "x", Screen.height,
      "| avail:", Screen.desktopAvailableWidth, "x", Screen.desktopAvailableHeight,
      "| crate:", bridge.screenWidth, "x", bridge.screenHeight,
      "at", bridge.screenX + "," + bridge.screenY,
      "| win:", mainWindow.width, "x", mainWindow.height,
      "| dpr:", Screen.devicePixelRatio)
  }

  // Qt can hand the window to a different screen at runtime (monitor
  // unplugged, compositor reshuffle). Re-announce so the crate re-measures.
  onScreenChanged: {
    if (bridge && bridge.isWayland && Screen.name)
      bridge.set_output_name(Screen.name)
  }

  property int posX: 0
  property int posY: 0
  // On Wayland we own the position, so posX/posY are authoritative. On X11 the
  // WM can move us without telling QML, so ask Qt where we actually ended up.
  readonly property int winX: mainWindow.wayland ? mainWindow.posX : mainWindow.x
  readonly property int winY: mainWindow.wayland ? mainWindow.posY : mainWindow.y

  // Compositor logical pixels per Qt logical pixel. Derived at runtime rather
  // than hardcoded, so it holds for any display scaling. Falls back to 1 until
  // the Wayland thread has reported an output.
  property real dragScale: (bridge && bridge.screenWidth > 0 && Screen.width > 0)
                           ? bridge.screenWidth / Screen.width
                           : 1.0

  // Margins are in compositor pixels, not Qt pixels, so every position in this
  // file lives in compositor units and anything Qt-sized is multiplied by
  // dragScale to get there.
  property int screenW: (bridge && bridge.screenWidth > 0) ? bridge.screenWidth : Screen.width
  property int screenH: (bridge && bridge.screenHeight > 0) ? bridge.screenHeight : Screen.height

  // the window's size in compositor pixels
  property int ghostW: Math.round(mainWindow.width * mainWindow.dragScale)
  property int ghostH: Math.round(mainWindow.height * mainWindow.dragScale)

  property bool dragging: false
  property bool wayland: bridge ? bridge.isWayland : true

  x: mainWindow.posX
  y: mainWindow.posY

  // Ghost appearance, in Qt units; scaled on the way to the crate.
  // Tune ghostRadius to match your compositor's corner rounding.
  property int ghostBorder: 2
  property int ghostRadius: 12
  property int ghostFillPct: 14

  readonly property bool legacy: bridge ? bridge.legacyWindows : false

  // Layer-shell settings are applied here rather than declared as properties,
  // because merely writing one is what turns the window into a layer surface --
  // there is no value meaning "off". Skipping them leaves an ordinary window
  // that the window manager positions and moves, which is what legacy mode is.
  //
  // Must run before the surface exists; main.py maps the window after loading.
  function applyLayerShell() {
    if (mainWindow.legacy) return
    LayerShell.Window.layer = LayerShell.Window.LayerOverlay
    // The monitor named by startup_output, or null for "compositor decides".
    // layer-shell-qt reads this when the surface is created and only falls back
    // to QWindow::screen() if it is null.
    LayerShell.Window.screen = bridge ? bridge.startupScreen : null
    LayerShell.Window.anchors = LayerShell.Window.AnchorTop | LayerShell.Window.AnchorLeft
    LayerShell.Window.keyboardInteractivity = LayerShell.Window.KeyboardInteractivityNone
    // Measure margins from the output edge rather than the usable area, so
    // these coordinates share an origin with the crate's overlay.
    LayerShell.Window.exclusionZone = -1
  }

  // Margins are double-buffered and must be re-applied whenever we move.
  onPosXChanged: if (!mainWindow.legacy) LayerShell.Window.margins = Qt.rect(mainWindow.posX, mainWindow.posY, 0, 0)
  onPosYChanged: if (!mainWindow.legacy) LayerShell.Window.margins = Qt.rect(mainWindow.posX, mainWindow.posY, 0, 0)

  property bool ocrActive: false
  readonly property bool overlayActive: bridge ? bridge.overlayActive : false
  // The card window to use: see "overlay" in CardPreviewWindow.qml.
  readonly property var cardPreviewWindow: overlayActive ? overlayCard : normalCard

  // Which surface the crate's drag ghost is currently moving. The drag
  // machinery is agnostic, so the answer has to be remembered here.
  property string dragTarget: ""
  // Remembered across activations so the dot stays where it was put.
  // -1 means "not placed yet", which resolves to the left edge, centred.
  property int dotX: -1
  property int dotY: -1

  // Bounding box of everything the scan recognised, compositor pixels. The
  // popup clears this rather than just the hovered word, so it never lands on
  // an earlier line of the same sentence.
  property int textX: 0
  property int textY: 0
  property int textW: 0
  property int textH: 0

  Rectangle {
    anchors.top: parent.top
    anchors.left: parent.left
    anchors.right: parent.right
    height: gearIcon.height + 5
    color: Qt.rgba(palette.window.r, palette.window.g, palette.window.b, 0.9)
    z: 1

    MouseArea {
      id: dragArea
      anchors.fill: parent
      cursorShape: Qt.OpenHandCursor
      // The compositor pins pointer focus to this surface until the button is
      // released (implicit grab), so motion cannot be tracked here. Hand the
      // drag to the crate, which owns a stationary full-screen overlay and
      // therefore sees real screen coordinates.
      onPressed: (mouse) => {
        // Legacy mode: the window manager owns the window, so ask it to move
        // it. No ghost, no coordinate maths, no crate involvement.
        if (mainWindow.legacy) {
          mainWindow.startSystemMove()
          return
        }
        if (mainWindow.dragging) return
        mainWindow.dragging = true
        var s = mainWindow.dragScale
        console.log("DRAG start | scale:", s,
                    "| pos:", mainWindow.posX, mainWindow.posY,
                    "| size:", mainWindow.width, mainWindow.height,
                    "| crate:", bridge.screenWidth, bridge.screenHeight)
        bridge.set_drag_style(palette.highlight.toString(),
                              Math.max(1, Math.round(mainWindow.ghostBorder * s)),
                              Math.round(mainWindow.ghostRadius * s),
                              mainWindow.ghostFillPct)
        bridge.start_window_drag(mainWindow.posX, mainWindow.posY,
                                 mainWindow.ghostW, mainWindow.ghostH,
                                 Math.round(mouse.x * s),
                                 Math.round(mouse.y * s))
      }
    }

    Text {
      id: closeIcon
      text: "✕"
      font.pointSize: 11 * mainWindow.s
      color: closeMouse.containsMouse ? "#e06c75" : palette.windowText
      anchors.top: parent.top
      anchors.right: ocrIcon.left
      anchors.margins: 5
      z: 1

      MouseArea {
        id: closeMouse
        anchors.fill: parent
        hoverEnabled: true
        onClicked: Qt.quit()
        cursorShape: Qt.PointingHandCursor
      }
    }

    Text {
      id: gearIcon
      text: "⚙"
      font.pointSize: 11 * mainWindow.s
      color: gearMouse.containsMouse ? Qt.hsva(palette.highlight.hsvHue, 0.8, palette.highlight.hsvValue, 1.0) : palette.windowText
      anchors.top: parent.top
      anchors.left: parent.left
      anchors.margins: 5
      z: 1

      MouseArea {
        id: gearMouse
        anchors.fill: parent
        hoverEnabled: true
        onClicked: settingsWindow.visible = !settingsWindow.visible
        cursorShape: Qt.PointingHandCursor
      }
    }

    Text {
      id: historyIcon
      text: "☰"
      font.pointSize: 11 * mainWindow.s
      color: historyMouse.containsMouse ? Qt.hsva(palette.highlight.hsvHue, 0.8, palette.highlight.hsvValue, 1.0) : palette.windowText
      anchors.top: parent.top
      anchors.right: parent.right
      anchors.margins: 5
      z: 1

      MouseArea {
        id: historyMouse
        anchors.fill: parent
        hoverEnabled: true
        onClicked: historyWindow.visible = !historyWindow.visible
        cursorShape: Qt.PointingHandCursor
      }
    }

    Text {
      id: ocrIcon
      text: "👁"
      font.pointSize: 11 * mainWindow.s
      color: mainWindow.ocrActive
        ? Qt.hsva(palette.highlight.hsvHue, 0.8, palette.highlight.hsvValue, 1.0)
        : ocrMouse.containsMouse
          ? Qt.hsva(palette.highlight.hsvHue, 0.8, palette.highlight.hsvValue, 1.0)
          : palette.windowText
      anchors.top: parent.top
      anchors.right: overlayIcon.left
      anchors.margins: 5
      z: 1

      MouseArea {
        id: ocrMouse
        anchors.fill: parent
        hoverEnabled: true
        onClicked: {
          bridge.toggle_ocr()
          mainWindow.ocrActive = !mainWindow.ocrActive
        }
        cursorShape: Qt.PointingHandCursor
      }
    }

    Text {
      id: overlayIcon
      text: "▣"
      font.pointSize: 11 * mainWindow.s
      color: mainWindow.overlayActive || overlayMouse.containsMouse
        ? Qt.hsva(palette.highlight.hsvHue, 0.8, palette.highlight.hsvValue, 1.0)
        : palette.windowText
      anchors.top: parent.top
      anchors.right: historyIcon.left
      anchors.margins: 5
      z: 1

      MouseArea {
        id: overlayMouse
        anchors.fill: parent
        hoverEnabled: true
        onClicked: bridge.toggle_overlay()
        cursorShape: Qt.PointingHandCursor
      }
    }
  }

  SystemPalette { id: palette }

  OverlayHintWindow {
    id: overlayHint
    onDismissed: bridge.set_overlay_active(false)
    onDragStarted: (mx, my) => {
      if (mainWindow.dragging) return
      mainWindow.dragging = true
      mainWindow.dragTarget = "dot"
      var s = mainWindow.dragScale
      var capsuleGap = Math.round((overlayHint.height - overlayHint.capsuleHeight) / 2 * s)
      bridge.set_drag_style(palette.highlight.toString(),
                            Math.max(1, Math.round(mainWindow.ghostBorder * s)),
                            Math.round(13 * s),
                            mainWindow.ghostFillPct)
      bridge.start_window_drag(overlayHint.posX, overlayHint.posY + capsuleGap,
                               Math.round(overlayHint.width * s),
                               Math.round(overlayHint.capsuleHeight * s),
                               Math.round(mx * s), Math.round(my * s))
    }
  }

  function placeDot() {
    var s = mainWindow.dragScale
    var w = Math.round(overlayHint.expandedWidth * s)
    var h = Math.round(overlayHint.height * s)
    if (mainWindow.dotX < 0 || mainWindow.dotY < 0) {
      // Left edge, vertically centred, out of the way of the text.
      mainWindow.dotX = 6
      mainWindow.dotY = Math.max(0, Math.round((mainWindow.screenH - h) / 2))
    }
    overlayHint.posX = Math.max(0, Math.min(mainWindow.screenW - w, mainWindow.dotX))
    overlayHint.posY = Math.max(0, Math.min(mainWindow.screenH - h, mainWindow.dotY))
  }

  // Anchored to the hovered word rather than to the main window, which is
  // hidden while the overlay is up. The rect arrives in compositor pixels,
  // the same units definitionWindow positions in, so only the popup's own
  // Qt-sized dimensions need scaling.
  // Fills the popup from a lookup, returning false when there is nothing to
  // show. Shared by the word strip and the overlay, which differ only in where
  // they then place it.
  // token >= 0 uses the part-of-speech aware lookup; a string falls back to
  // the plain one, which is what a text selection needs.
  function fillDefinition(token) {
    var res = (typeof token === "number") ? bridge.lookup_token(token)
                                          : bridge.lookup(token)
    if (res === "")
      return false
    var results = JSON.parse(res)
    var first = results[0]
    definitionWindow.word = first.Kanji
    definitionWindow.reading = first.Reading
    definitionWindow.pos = first["Part of Speech"].join(", ")
    definitionWindow.freq = first.Frequency ? "JPDB: " + first.Frequency : ""
    definitionWindow.currentResults = results
    return true
  }

  function showOverlayLookup(x, y, w, h, token) {
    if (!mainWindow.fillDefinition(token)) {
      // Moving with buttons never "leaves" a word, so nothing else would
      // take the previous word's popup away.
      if (bridge.padNavigating)
        definitionWindow.visible = false
      else
        hideTimer.restart()
      return
    }

    var ds = mainWindow.dragScale
    var defW = Math.round(definitionWindow.width * ds)
    var defH = Math.round(definitionWindow.height * ds)

    var sx = x
    if (sx + defW > mainWindow.screenW) sx = mainWindow.screenW - defW - 8
    if (sx < 0) sx = 0

    // Clear of the whole text block, not just the hovered word: a sentence
    // wraps over several lines and opening upward from the last one would
    // cover the lines being read.
    var blockTop = mainWindow.textH > 0 ? mainWindow.textY : y
    var blockBottom = mainWindow.textH > 0
      ? mainWindow.textY + mainWindow.textH : y + h
    var sy = blockTop - defH - 8
    if (sy < 0) {
      sy = blockBottom + 8
      // Neither side fits, so sit below and accept the clamp.
      if (sy + defH > mainWindow.screenH)
        sy = Math.max(0, mainWindow.screenH - defH - 8)
    }
    definitionWindow.posX = sx
    definitionWindow.posY = sy
    hideTimer.stop()
    definitionWindow.visible = true
  }

  SettingsWindow { id: settingsWindow }
  DefinitionWindow { id: definitionWindow }
  HistoryWindow { id: historyWindow }
  PadHintWindow {
    cardOpen: mainWindow.cardPreviewWindow.visible
    visible: bridge !== null && bridge.padConnected && bridge.screenFrozen
  }
  CardPreviewWindow {
    id: normalCard
    onVisibleChanged: bridge.set_window_open(visible)
  }
  CardPreviewWindow {
    id: overlayCard
    overlay: true
    onVisibleChanged: bridge.set_window_open(visible)
  }

  FirstRunWindow {
    id: firstWindow
    Component.onCompleted: {
      if (!bridge.has_dictionaries() || !bridge.unidicReady) {
          firstWindow.visible = true
      }
    }
  }

  // grace period so the cursor can travel from the word onto the popup
  Timer {
    id: hideTimer
    interval: 250
    onTriggered: {
      // Never hide something the pointer is sitting on. onPopupHoveredChanged
      // restarts this once the pointer actually leaves.
      if (definitionWindow.popupHovered)
        return
      // Picked with the controller: the pointer has no say in it.
      if (bridge.padNavigating)
        return
      // In legacy mode the compositor places the popup beside the main window
      // rather than under the cursor, so the pointer cannot reach it within
      // the timeout and it would close before it could be read or scrolled.
      // It stays up instead until the next lookup replaces it.
      if (mainWindow.legacy)
        return
      definitionWindow.visible = false
    }
  }

  Connections {
    target: definitionWindow
    function onPopupHoveredChanged() {
      if (definitionWindow.popupHovered)
        hideTimer.stop()
      else if (definitionWindow.visible)
        hideTimer.restart()
    }
  }

  Connections {
      target: bridge
      function onOcrMessage(message) {
          console.log("OCR:", message)
      }
  }

  Connections {
    target: bridge
    function onWordsChanged() {
      sentenceEdit.hoverIndex = -1
    }
    // final position from the crate, in compositor pixels, applied once
    function onWindowMoved(x, y) {
      if (mainWindow.dragTarget === "dot") {
        var s = mainWindow.dragScale
        var w = Math.round(overlayHint.expandedWidth * s)
        var h = Math.round(overlayHint.height * s)
        mainWindow.dotX = Math.max(0, Math.min(mainWindow.screenW - w, x))
        mainWindow.dotY = Math.max(0, Math.min(mainWindow.screenH - h, y))
        overlayHint.posX = mainWindow.dotX
        overlayHint.posY = mainWindow.dotY
        mainWindow.dragTarget = ""
        mainWindow.dragging = false
        // Margins are double-buffered; this surface has to render to apply them.
        bridge.nudge_object(overlayHint)
        return
      }
      console.log("DRAG end | crate returned:", x, y)
      // Already output-local: the drag overlay is a layer surface anchored to
      // our output, and Wayland pointer coordinates are surface-local. Do NOT
      // subtract the output origin here -- that double-corrects and, on a
      // monitor whose origin is below the others, drives y negative so every
      // drop clamps to the top edge.
      mainWindow.posX = Math.max(0, Math.min(mainWindow.screenW - mainWindow.ghostW, x))
      mainWindow.posY = Math.max(0, Math.min(mainWindow.screenH - mainWindow.ghostH, y))
      mainWindow.dragging = false
      bridge.nudge()
    }
    function onWindowDragCancelled() {
      mainWindow.dragTarget = ""
      mainWindow.dragging = false
    }
    function onOverlayActiveChanged() {
      var on = bridge.overlayActive
      if (on) {
        mainWindow.placeDot()
        bridge.set_highlight_color(palette.highlight.toString())
        overlayHint.visible = true
        // Hiding the main window removes the only other way back, so keep it
        // if the hint did not actually map. Better an overlay with the window
        // still on screen than one with no exit at all.
        // Only hide the main window once the dot has actually mapped,
        // otherwise there would be no way back.
        if (overlayHint.visible)
          mainWindow.visible = false
      } else {
        overlayHint.visible = false
        definitionWindow.visible = false
        mainWindow.visible = true
      }
    }
    function onCardRequested() { definitionWindow.mine() }
    function onCardAction(action) {
      if (action === "confirm") mainWindow.cardPreviewWindow.add()
      else if (action === "back") mainWindow.cardPreviewWindow.visible = false
      else if (action === "up") mainWindow.cardPreviewWindow.scrollBy(-60)
      else if (action === "down") mainWindow.cardPreviewWindow.scrollBy(60)
    }
    function onPadScroll(amount) {
      if (mainWindow.cardPreviewWindow.visible)
        mainWindow.cardPreviewWindow.scrollBy(amount * 12)
      else if (definitionWindow.visible)
        definitionWindow.scrollBy(amount * 12)
    }
    function onScreenFrozenChanged() {
      // Whatever the popup was showing belongs to the other picture.
      hideTimer.stop()
      definitionWindow.visible = false
      if (bridge.screenFrozen) {
        // The frozen picture opened on top of the dot. Opening the dot again
        // puts it back above, so there is still a way out of the overlay.
        overlayHint.visible = false
        overlayHint.visible = true
      }
    }
    function onOcrHovered(index, x, y, w, h, lemma) {
      mainWindow.showOverlayLookup(x, y, w, h, index)
    }
    function onOcrHoverEnded() {
      // Hover intent delays this by HOVER_DWELL, so by the time it arrives the
      // pointer is often already on the popup. Restarting then is fatal:
      // popupHovered is already true, so no change fires afterwards and
      // nothing cancels the timer. The strip never hits this because there the
      // exit fires before the popup is entered.
      if (definitionWindow.popupHovered)
        return
      hideTimer.restart()
    }
    function onOcrBoundsChanged(x, y, w, h) {
      mainWindow.textX = x
      mainWindow.textY = y
      mainWindow.textW = w
      mainWindow.textH = h
    }
  }

  MouseArea {
    anchors.fill: parent
    z: -1
  }

  Flickable {
    id: sentenceFlick
    anchors.fill: parent
    contentHeight: sentenceArea.height
    clip: true
    ScrollBar.vertical: ScrollBar {
      policy: sentenceArea.height > sentenceFlick.height ? ScrollBar.AlwaysOn : ScrollBar.AlwaysOff
      background: Rectangle { color: palette.base }
      contentItem: Rectangle {
        implicitWidth: 6
        color: palette.light
        radius: 3
      }
    }

    Item {
      id: sentenceArea
      width: mainWindow.width
      height: sentenceEdit.implicitHeight + 35

      TextEdit {
        id: sentenceEdit
        x: 10
        y: 25
        width: parent.width - 20
        textFormat: TextEdit.RichText
        text: sentenceEdit.buildHtml(bridge ? bridge.sentence : "", sentenceEdit.hoverIndex)
        readOnly: true
        selectByMouse: true
        wrapMode: TextEdit.Wrap
        color: palette.windowText
        font.family: bridge ? bridge.clipboardFont : "Noto Sans CJK JP"
        font.pointSize: (bridge ? bridge.clipboardFontSize : 12) * mainWindow.s

        property bool shiftHeld: false
        property int hoverIndex: -1
        property real lastMx: -1
        property real lastMy: -1

        selectionColor: {
          var light = palette.window.hsvValue >= 0.5
          var c = Qt.darker(palette.highlight, light ? 2.2 : 1.5)
          return Qt.rgba(c.r, c.g, c.b, light ? 0.6 : 0.9)
        }

        MouseArea {
          anchors.fill: parent
          acceptedButtons: Qt.NoButton
          hoverEnabled: true
          cursorShape: sentenceEdit.shiftHeld ? Qt.IBeamCursor : Qt.ArrowCursor
          onPositionChanged: (mouse) => {
            sentenceEdit.shiftHeld = (mouse.modifiers & Qt.ShiftModifier) !== 0
            sentenceEdit.updateHover(mouse.x, mouse.y, mouse.modifiers)
          }
          onExited: {
            sentenceEdit.shiftHeld = false
            sentenceEdit.leave()
          }
        }

        onSelectedTextChanged: selectionTimer.restart()

        Timer {
          id: selectionTimer
          interval: 300
          onTriggered: {
            var sel = sentenceEdit.selectedText.trim()
            if (sel.length > 0) {
              sentenceEdit.showLookup(sel, sentenceEdit.selectionStart, sentenceEdit.selectionEnd)
            }
          }
        }
        Timer {
          id: transitTimer
          interval: 120
          onTriggered: sentenceEdit.resolveHover(sentenceEdit.lastMx, sentenceEdit.lastMy)
        }
        

        function esc(s) {
          return s.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
        }

        // colour just the hovered token, like the old per-word Text did
        function buildHtml(sentence, idx) {
          if (!sentence) return ""
          var ws = bridge ? bridge.words : []
          if (idx < 0 || idx >= ws.length) return esc(sentence)
          var t = ws[idx]
          return esc(sentence.substring(0, t.start))
               + '<span style="color:' + palette.highlight + '">'
               + esc(sentence.substring(t.start, t.end))
               + '</span>'
               + esc(sentence.substring(t.end))
        }

        // positionAt gives the nearest caret boundary, not the character under
        // the cursor — convert by checking which side of the caret we're on
        function charAt(mx, my) {
          var p = positionAt(mx, my)
          var r = positionToRectangle(p)
          return (mx < r.x) ? p - 1 : p
        }

        function tokenAt(pos) {
          var ws = bridge ? bridge.words : []
          for (var i = 0; i < ws.length; i++)
            if (pos >= ws[i].start && pos < ws[i].end) return i
          return -1
        }

        function updateHover(mx, my, mods) {
          if (mods & Qt.ShiftModifier) return   // selecting: don't touch the text
          if (selectedText.length > 0) return

          var dx = mx - lastMx
          var dy = my - lastMy
          lastMx = mx
          lastMy = my

          // Heading toward the popup? Then tokens under the cursor are transit,
          // not intent — leave the popup showing what is actually being read.
          // The timer still resolves it if the cursor stops here.
          if (definitionWindow.visible && Math.abs(dy) > Math.abs(dx)) {
            var popupAbove = definitionWindow.posY < mainWindow.winY
            if (popupAbove ? (dy < 0) : (dy > 0)) {
              transitTimer.restart()
              return
            }
          }

          transitTimer.stop()
          resolveHover(mx, my)
        }

        function resolveHover(mx, my) {
          var idx = tokenAt(charAt(mx, my))
          if (idx === hoverIndex) return
          hoverIndex = idx
          if (idx < 0) {
            hideTimer.restart()
            return
          }
          var tok = bridge.words[idx]
          showLookup(tok.lemma, tok.start, tok.end)
        }

        function leave() {
          transitTimer.stop()
          lastMx = -1
          lastMy = -1
          hoverIndex = -1
          if (definitionWindow.visible && !definitionWindow.popupHovered)
            hideTimer.restart()
        }

        function showLookup(term, start, end) {
          if (!mainWindow.fillDefinition(term)) {
            hideTimer.restart()
            return
          }

          if (start >= 0) {
            var r = positionToRectangle(start)
            // scene coords handle the Flickable offset and nesting for us
            var p = mapToItem(null, r.x, r.y + r.height)
            console.log("POPUP | win:", mainWindow.posX, mainWindow.posY,
                        "| p.x:", p.x,
                        "| defW/H:", definitionWindow.width, definitionWindow.height,
                        "| screenW/H:", mainWindow.screenW, mainWindow.screenH,
                        "| scale:", mainWindow.dragScale)
            var ds = mainWindow.dragScale
            var defW = Math.round(definitionWindow.width * ds)
            var defH = Math.round(definitionWindow.height * ds)
            var sx = mainWindow.winX + Math.round(p.x * ds)
            if (sx + defW > mainWindow.screenW)
              sx = mainWindow.screenW - defW - 8
            if (sx < 0)
              sx = 0
            // prefer above the window; fall below only when there is no room
            var sy = mainWindow.winY - defH - 4
            if (sy < 0) {
              sy = mainWindow.winY + mainWindow.ghostH + 4
              if (sy + defH > mainWindow.screenH)
                sy = Math.max(0, mainWindow.screenH - defH - 8)
            }
            definitionWindow.posX = sx
            definitionWindow.posY = sy
          
          }

          hideTimer.stop()
          definitionWindow.visible = true
        }
      }
    }
  }

  Rectangle {
    anchors.fill: parent
    z: 1000
    visible: bridge && bridge.ocrLoading
    color: Qt.rgba(palette.window.r, palette.window.g, palette.window.b, 0.85)

    Column {
      anchors.centerIn: parent
      spacing: 12
      BusyIndicator {
        running: bridge && bridge.ocrLoading
        anchors.horizontalCenter: parent.horizontalCenter
      }
      Text {
        text: "Loading OCR model…"
        color: palette.windowText
        font.family: "Noto Sans CJK JP"
        anchors.horizontalCenter: parent.horizontalCenter
      }
    }
  }
}
