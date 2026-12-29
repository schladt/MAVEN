"""Small local Herdr surfaces for disposable overlay and rollout tests."""


def desktop(home):
    tabs = home / 'mods/sheet-tabs'
    files = home / 'mods/files'
    for directory in (tabs, files):
        directory.mkdir(parents=True, exist_ok=True)
    (tabs / 'sidebar.js').write_text('export function findNode() { return {}; }')
    (tabs / 'main.js').write_text('''
import { View, div } from "gpui-kit";
import { h_flex, ScrollHandle } from "gpui-base";
import { run, spaces, panes, checking, theme } from "herdr";
import { findNode } from "./sidebar.js";
export default class Fixture extends View {
  init(p, cx) { this.scroll = ScrollHandle.new(); }
  render() {
    const panelWidths = 120, tabRoom = 600;
    const iconWidths = 48, panelIcons = true, panelLabels = true;
    const tabWidth = tabRoom - panelWidths;
    const root = {}, t = theme(), enabled = ["changes"], stop = () => {};
    return h_flex().child("Files")
      .when(panelIcons && enabled.includes("changes"), el => el.child("Changes"));
  }
}
''')
    (files / 'main.js').write_text('''
import { View, div } from "gpui-kit";
import { window, exec } from "herdr";
const under = (root, path) => root + "/" + path;
export default class Fixture extends View {
  current(context) { return this.context === context; }
  render() {
    const { entry, prefix } = this;
    const path = prefix ? prefix + "/x" : "x";
    const t = {}, v_flex = div;
    return div().id("entry")
      .when(!this.file, el => el.child(v_flex().id("files-tree")))
      .on_click((_e, cx) => entry.dir ? this.toggle(path, cx) : this.show(path, cx));
  }
}
''')
