import QtQuick
import QtQuick.Window
import org.kde.layershell 1.0 as LayerShell

// Which button does what, along the bottom of the frozen screen.
Window {
    id: root
    // Clicks go through it, to whatever is underneath.
    flags: Qt.Tool | Qt.WindowStaysOnTopHint | Qt.FramelessWindowHint
           | Qt.WindowDoesNotAcceptFocus | Qt.WindowTransparentForInput
    color: "transparent"
    transientParent: null
    visible: false

    property bool cardOpen: false
    // Overall size: every measurement below is multiplied by this.
    property real s: (bridge ? bridge.uiScale : 1.0) * 0.7
    readonly property var hints: cardOpen
        ? [{ keys: ["cross"], label: "Add" },
           { keys: ["circle"], label: "Cancel" },
           { keys: ["dpad"], label: "Scroll" }]
        : [{ keys: ["dpad"], label: "Words" },
           { keys: ["L1", "R1"], label: "Text blocks" },
           { keys: ["triangle"], label: "Card" },
           { keys: ["circle"], label: "Back" }]

    width: Math.ceil(row.implicitWidth + 48 * s)
    height: Math.ceil(row.implicitHeight + 22 * s)

    Component.onCompleted: {
        if (bridge && bridge.legacyWindows) return
        LayerShell.Window.layer = LayerShell.Window.LayerOverlay
        LayerShell.Window.screen = bridge ? bridge.startupScreen : null
        LayerShell.Window.anchors = LayerShell.Window.AnchorBottom
        LayerShell.Window.margins = Qt.rect(0, 0, 0, 28)
        LayerShell.Window.keyboardInteractivity = LayerShell.Window.KeyboardInteractivityNone
        LayerShell.Window.exclusionZone = -1
    }

    // Always dark, whatever the desktop theme: the PlayStation colours are
    // made for a dark button, and it has to stand out from any game.
    Rectangle {
        anchors.fill: parent
        radius: height / 2
        color: "#f0101114"
        border.color: "#50ffffff"
        border.width: 1
    }

    // A line with round ends. The symbols are made of these rather than of
    // characters, which look different, or are missing, from font to font.
    component Stroke: Rectangle {
        height: 2.6 * root.s
        radius: height / 2
        antialiasing: true
    }

    component PadButton: Item {
        id: button
        property string key: ""
        readonly property bool isFace: ["triangle", "circle", "cross"].includes(key)
        readonly property bool isDpad: key === "dpad"
        readonly property real u: root.s

        implicitHeight: 32 * u
        implicitWidth: isFace || isDpad ? 32 * u : 40 * u

        // The button itself.
        Rectangle {
            visible: !button.isDpad
            anchors.centerIn: parent
            width: parent.width
            height: button.isFace ? parent.height : 26 * button.u
            radius: button.isFace ? height / 2 : 7 * button.u
            color: "#2b2d33"
            border.color: "#6b6e78"
            border.width: 1
            antialiasing: true
        }

        // L1 and R1
        Text {
            visible: !button.isFace && !button.isDpad
            anchors.centerIn: parent
            text: button.key
            color: "white"
            font.bold: true
            font.pixelSize: 16 * button.u
        }

        // Triangle: three sides around the middle.
        Item {
            visible: button.key === "triangle"
            anchors.centerIn: parent
            anchors.verticalCenterOffset: 2 * button.u
            Repeater {
                model: 3
                Item {
                    id: side
                    required property int index
                    rotation: index * 120
                    Stroke {
                        width: 17.5 * button.u
                        x: -width / 2
                        y: 4.8 * button.u - height / 2
                        color: "#40e2a0"
                    }
                }
            }
        }

        Rectangle {
            visible: button.key === "circle"
            anchors.centerIn: parent
            width: 17 * button.u
            height: width
            radius: width / 2
            color: "transparent"
            border.color: "#ff6666"
            border.width: 2.6 * button.u
            antialiasing: true
        }

        Repeater {
            model: button.key === "cross" ? [45, -45] : []
            Stroke {
                required property int modelData
                anchors.centerIn: parent
                width: 20 * button.u
                rotation: modelData
                color: "#7cb2e8"
            }
        }

        // D-pad
        Repeater {
            model: button.isDpad ? [0, 90] : []
            Rectangle {
                required property int modelData
                anchors.centerIn: parent
                width: 28 * button.u
                height: 10 * button.u
                radius: 2.5 * button.u
                rotation: modelData
                color: "#e8e9ec"
                antialiasing: true
            }
        }
    }

    Row {
        id: row
        anchors.centerIn: parent
        spacing: 28 * root.s
        Repeater {
            model: root.hints
            Row {
                id: hint
                required property var modelData
                spacing: 9 * root.s
                Repeater {
                    model: hint.modelData.keys
                    PadButton {
                        required property string modelData
                        key: modelData
                    }
                }
                Text {
                    anchors.verticalCenter: parent.verticalCenter
                    text: hint.modelData.label
                    color: "white"
                    font.pixelSize: 20 * root.s
                    font.weight: Font.DemiBold
                }
            }
        }
    }
}
