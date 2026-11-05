// ExtendScript side. Returns plain "OK|..." / "ERR|..." strings (old ExtendScript has no JSON).
function autocutSelectedPath() {
  try {
    var seq = app.project.activeSequence;
    if (!seq) return "ERR|No active sequence. Open a sequence and select a clip.";
    var sel = seq.getSelection();
    for (var i = 0; i < sel.length; i++) {
      var pi = sel[i].projectItem;
      if (pi && pi.getMediaPath) {
        var p = pi.getMediaPath();
        if (p) return "OK|" + p;
      }
    }
    return "ERR|Select a clip in the timeline first.";
  } catch (e) { return "ERR|" + e; }
}

function autocutImport(xmlPath) {
  try {
    var bin = app.project.getInsertionBin();
    var ok = app.project.importFiles([xmlPath], true, bin, false);
    return ok ? "OK|imported" : "ERR|Premiere refused the import";
  } catch (e) { return "ERR|" + e; }
}
