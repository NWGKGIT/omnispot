import QtQuick
import QtQuick.Layouts
import Quickshell
import qs.Commons
import qs.Ui

KeyboardPanel {
  id: root
  property QtObject state

  readonly property var status: state ? state.status : ({})
  readonly property color foreground: bar ? bar.foreground : Color.foreground
  readonly property color dim: Qt.darker(foreground, 1.55)
  readonly property color urgent: bar ? bar.urgent : Color.urgent
  readonly property string fontFamily: bar ? bar.fontFamily : Style.font.family
  readonly property bool sharingWifi: root.status.station !== "" && root.status.station !== undefined
  readonly property int clientCount: root.status.clients ? root.status.clients.length : 0

  // Unsaved edits. null means the fields mirror the saved profile.
  property var draft: null
  property bool showPassword: false
  readonly property var shown: draft || {ssid: root.status.ssid || "", password: root.status.password || "", band: root.status.band || "any"}
  readonly property bool dirty: draft !== null &&
    (draft.ssid !== root.status.ssid || draft.password !== root.status.password || draft.band !== root.status.band)

  function utf8ByteLength(str) {
    var bytes = 0
    for (var i = 0; i < str.length; i++) {
      var code = str.charCodeAt(i)
      if (code < 0x80) bytes += 1
      else if (code < 0x800) bytes += 2
      else if (code >= 0xD800 && code <= 0xDBFF && i + 1 < str.length) {
        bytes += 4
        i++
      } else bytes += 3
    }
    return bytes
  }

  function hasControlChars(str) {
    for (var i = 0; i < str.length; i++) {
      var code = str.charCodeAt(i)
      if (code < 32 || code === 127) return true
    }
    return false
  }

  function isPrintableAscii(str) {
    for (var i = 0; i < str.length; i++) {
      var code = str.charCodeAt(i)
      if (code < 32 || code >= 127) return false
    }
    return true
  }

  readonly property string draftError: !dirty ? "" :
    (utf8ByteLength(shown.ssid) < 1 || utf8ByteLength(shown.ssid) > 32 || hasControlChars(shown.ssid))
      ? "Network name must be 1-32 bytes" :
    (shown.password.length < 8 || shown.password.length > 63 || !isPrintableAscii(shown.password))
      ? "Password must be 8-63 printable ASCII characters" : ""

  function edit(key, value) {
    if (root.state && root.state.error !== "") root.state.clearError()
    var next = {ssid: shown.ssid, password: shown.password, band: shown.band}
    next[key] = value
    draft = next
  }

  function heroMeta() {
    if (!state) return ""
    if (state.action === "start") return "Turning on…"
    if (state.action === "stop") return "Turning off…"
    if (state.action === "set") return "Saving…"
    if (state.action === "setup") return "Setting up…"
    if (root.status.on) return "Sharing " + (root.status.uplink || "internet") + " · " +
      (clientCount === 1 ? "1 device" : clientCount + " devices")
    if (state.setupNeeded) return "Setup needed"
    return root.status.uplink ? "Off · will share " + root.status.uplink : "Off · no internet connection to share"
  }

  function switchPanel(direction) {
    if (bar && typeof bar.switchPanelFrom === "function")
      return bar.switchPanelFrom(root.owner || root, direction)
    return false
  }

  // Hide revealed password whenever the panel closes so it isn't left exposed.
  onOpenChanged: if (!open) root.showPassword = false

  focusTarget: keyCatcher
  contentWidth: fittedContentWidth(Style.space(360))
  contentHeight: fittedContentHeight(column.implicitHeight)

  PanelKeyCatcher {
    id: keyCatcher
    anchors.fill: parent
    blocked: (ssidField && ssidField.activeFocus) || (passwordField && passwordField.activeFocus)
    onCloseRequested: {
      if (root.state) root.state.clearError()
      root.close()
    }
    onTabRequested: function(direction) { root.switchPanel(direction) }

    ColumnLayout {
      id: column
      anchors.left: parent.left
      anchors.right: parent.right
      spacing: Style.space(12)

    // Only clear unsaved draft edits after a successful save (not start/stop).
    Connections {
      target: root.state
      function onSaved() {
        root.draft = null
      }
      function onPasswordGenerated(password) {
        root.edit("password", password)
        root.showPassword = true
      }
    }

    PanelHero {
      id: hero
      Layout.fillWidth: true
      title: "Mobile hotspot"
      meta: root.heroMeta()
      foreground: root.foreground
      fontFamily: root.fontFamily
      iconOpacity: root.status.on ? 1.0 : 0.5
      iconComponent: Component {
        Text {
          text: "󰀂"
          color: root.foreground
          font.family: "Symbols Nerd Font"
          font.pixelSize: Style.font.display
        }
      }
      trailingControl: Component {
        ToggleSwitch {
          checked: root.status.on === true
          busy: root.state && (root.state.action === "start" || root.state.action === "stop")
          interactive: root.state && !root.state.busy && (root.status.on || !root.state.setupNeeded)
          foreground: root.foreground
          onToggled: root.state.toggle()
        }
      }
    }

    RowLayout {
      Layout.fillWidth: true
      visible: root.state && root.state.error !== ""
      spacing: Style.space(8)
      Text {
        Layout.fillWidth: true
        text: root.state ? root.state.error : ""
        textFormat: Text.PlainText
        color: root.urgent
        font.family: root.fontFamily
        wrapMode: Text.WordWrap
      }
      PanelActionButton {
        iconText: "󰅖"
        tooltipText: "Dismiss"
        foreground: root.urgent
        onClicked: if (root.state) root.state.clearError()
      }
    }

    RowLayout {
      Layout.fillWidth: true
      visible: root.state && root.state.setupNeeded && !root.status.on
      spacing: Style.space(8)
      Text {
        Layout.fillWidth: true
        text: "The hotspot needs a one-time admin setup. It installs a small helper. Requires hostapd (install with 'sudo pacman -S hostapd' if missing)."
        textFormat: Text.PlainText
        color: root.dim
        font.family: root.fontFamily
        wrapMode: Text.WordWrap
      }
      Button {
        text: "Set up"
        bordered: true
        foreground: root.foreground
        fontFamily: root.fontFamily
        enabled: !root.state.busy
        onClicked: root.state.setup()
      }
    }

    PanelSeparator { Layout.fillWidth: true; foreground: root.foreground }

    PanelSectionHeader { text: "NETWORK NAME"; foreground: root.foreground; fontFamily: root.fontFamily }
    TextField {
      id: ssidField
      Layout.fillWidth: true
      text: root.shown.ssid
      foreground: root.foreground
      font.family: root.fontFamily
      maximumLength: 32
      onTextEdited: root.edit("ssid", text)
      Keys.onEscapePressed: root.close()
    }

    PanelSectionHeader { text: "PASSWORD"; foreground: root.foreground; fontFamily: root.fontFamily }
    RowLayout {
      Layout.fillWidth: true
      spacing: Style.space(4)
      TextField {
        id: passwordField
        Layout.fillWidth: true
        text: root.shown.password
        password: !root.showPassword
        foreground: root.foreground
        font.family: root.fontFamily
        maximumLength: 63
        onTextEdited: root.edit("password", text)
        Keys.onEscapePressed: root.close()
      }
      PanelActionButton {
        iconText: root.showPassword ? "󰈉" : "󰈈"
        tooltipText: root.showPassword ? "Hide password" : "Show password"
        foreground: root.foreground
        onClicked: root.showPassword = !root.showPassword
      }
      PanelActionButton {
        iconText: "󰑐"
        tooltipText: "Generate a new password"
        foreground: root.foreground
        onClicked: if (root.state) root.state.generatePassword()
      }
    }

    PanelSectionHeader { text: "BAND"; foreground: root.foreground; fontFamily: root.fontFamily }
    RowLayout {
      Layout.fillWidth: true
      visible: root.sharingWifi
      spacing: Style.space(6)
      Text {
        text: "󰤨"
        color: root.dim
        font.family: "Symbols Nerd Font"
        font.pixelSize: Style.font.body
      }
      Text {
        Layout.fillWidth: true
        wrapMode: Text.WordWrap
        text: "While connected to " + (root.status.station || "Wi-Fi") + ", the hotspot uses that network's band. Your choice applies when Wi-Fi is disconnected."
        textFormat: Text.PlainText
        color: root.dim
        font.family: root.fontFamily
        font.pixelSize: Style.font.body
      }
    }

    Dropdown {
      id: bandDropdown
      Layout.fillWidth: true
      showLabel: false
      options: [{value: "any", label: "Any available"}, {value: "2.4", label: "2.4 GHz"}, {value: "5", label: "5 GHz"}]
      fontFamily: root.fontFamily
      onChanged: function(value) { root.edit("band", value) }
    }

    Binding {
      target: bandDropdown
      property: "value"
      value: root.shown.band
    }

    RowLayout {
      Layout.fillWidth: true
      visible: root.dirty
      spacing: Style.space(8)
      Text {
        Layout.fillWidth: true
        text: root.draftError || (root.status.on ? "Saving restarts the hotspot" : "")
        textFormat: Text.PlainText
        color: root.draftError ? root.urgent : root.dim
        font.family: root.fontFamily
        wrapMode: Text.WordWrap
      }
      Button {
        text: "Cancel"
        foreground: root.foreground
        fontFamily: root.fontFamily
        onClicked: {
          root.draft = null
          if (root.state) root.state.clearError()
        }
      }
      Button {
        text: "Save"
        bordered: true
        foreground: root.foreground
        fontFamily: root.fontFamily
        enabled: root.draftError === "" && !root.state.busy
        onClicked: root.state.save(root.shown.ssid, root.shown.password, root.shown.band)
      }
    }

    PanelSeparator { Layout.fillWidth: true; visible: root.status.on; foreground: root.foreground }

    PanelSectionHeader {
      visible: root.status.on
      text: "CONNECTED DEVICES (" + root.clientCount + ")"
      foreground: root.foreground
      fontFamily: root.fontFamily
    }

    Text {
      visible: root.status.on && root.clientCount === 0
      text: "No devices connected"
      textFormat: Text.PlainText
      color: root.dim
      font.family: root.fontFamily
    }

    Repeater {
      model: root.status.on ? root.status.clients : []
      delegate: RowLayout {
        Layout.fillWidth: true
        Text {
          Layout.fillWidth: true
          text: modelData.name || modelData.mac
          textFormat: Text.PlainText
          color: root.foreground
          font.family: root.fontFamily
          elide: Text.ElideRight
        }
        Text {
          text: modelData.ip
          textFormat: Text.PlainText
          color: root.dim
          font.family: root.fontFamily
        }
      }
    }
  }
}
}
