// ExtendScript side. Returns plain "OK|..." / "ERR|..." strings (classic ExtendScript has no JSON;
// multi-field returns are -delimited instead).
//
// autocutCutInPlace() edits the CURRENT sequence directly instead of importing a new one: the dead
// air is removed from the clip where it sits, and every surviving piece stays a trim of the original
// source media, fully re-editable in Premiere afterward. Nothing is rendered. Three ways to do that
// are implemented (Extract edit, razor + lift + ripple, rebuild from trimmed sub-clips) but only
// REBUILD is in the ladder on this install — see the long comment above autocutCutInPlace for why
// the other two are kept and not run.
//
// autocutProbeEdit() is the read-only companion: it reports what the timeline-editing API on this
// install actually is, without editing anything. Run it first when something here fails.
//
// The public Premiere DOM can't split a track item, so parts of this go through the undocumented QE
// ("Quality Engineering") object (app.enableQE()), whose method signatures are reverse-engineered
// from community usage and differ between versions. Confirmed against this project's own install:
// QE Time = {frames, secs, ticks, timecode} (2026-11-05, note .secs); method NAMES via .reflect but
// never their parameters; and, 2026-11-06, that qeSeq.extract() really does ripple-delete the
// sequence's in/out range — which is how this works today, with no split needed at all.
// Nothing here trusts a call because it didn't throw: every destructive step is measured against the
// public DOM before and after, and a step that can't be confirmed aborts with a dump of the real
// object instead of guessing on. That discipline is what found extract after razor went nowhere.
//
// TEST ON A DUPLICATED SEQUENCE FIRST. This runs several destructive operations in a row across
// possibly several tracks; a failure partway through can leave the timeline half-edited.

var TICKS_PER_SECOND = 254016000000; // Premiere's fixed internal tick rate (confirmed via diagnostic)

// All real (media-backed) clips on a sequence's video+audio tracks, as {item, path, trackType,
// trackIndex, ci, seq}.
function clipsOf(seq) {
  var all = [];
  for (var vi = 0; vi < seq.videoTracks.numTracks; vi++) {
    var vtrack = seq.videoTracks[vi];
    for (var ci = 0; ci < vtrack.clips.numItems; ci++) {
      var vitem = vtrack.clips[ci];
      if (vitem.projectItem && vitem.projectItem.getMediaPath && vitem.projectItem.getMediaPath())
        all.push({ item: vitem, path: vitem.projectItem.getMediaPath(), trackType: "video", trackIndex: vi, ci: ci, seq: seq });
    }
  }
  for (var ai = 0; ai < seq.audioTracks.numTracks; ai++) {
    var atrack = seq.audioTracks[ai];
    for (var acl = 0; acl < atrack.clips.numItems; acl++) {
      var aitem = atrack.clips[acl];
      if (aitem.projectItem && aitem.projectItem.getMediaPath && aitem.projectItem.getMediaPath())
        all.push({ item: aitem, path: aitem.projectItem.getMediaPath(), trackType: "audio", trackIndex: ai, ci: acl, seq: seq });
    }
  }
  return all;
}

// Groups clips that share the same [start,end] on the timeline — a linked video+audio edit is two
// separate TrackItems with identical bounds, but it's one clip to a human. Confirmed necessary
// 2026-11-05: a sequence with one video clip + its linked audio read as "2 clips", breaking the
// sole-clip fallback below until bounds-grouping was added.
function groupByBounds(clips) {
  var groups = [];
  for (var i = 0; i < clips.length; i++) {
    var c = clips[i], s = c.item.start.seconds, e = c.item.end.seconds, placed = false;
    for (var g = 0; g < groups.length; g++) {
      var gs = groups[g][0].item.start.seconds, ge = groups[g][0].item.end.seconds;
      if (Math.abs(gs - s) < 0.001 && Math.abs(ge - e) < 0.001) { groups[g].push(c); placed = true; break; }
    }
    if (!placed) groups.push([c]);
  }
  return groups;
}

// Prefer the video item as the group's representative (its projectItem is the AV source); any
// item in the group works equally for identifying the clip, since autocutSelectedClipInfo finds
// the rest via its own companion scan anyway.
function representative(group) {
  for (var i = 0; i < group.length; i++) if (group[i].trackType === "video") return group[i];
  return group[0];
}

// Explicit selection wins; else the only clip, if there's exactly one (linked video+audio counts
// as one); else whatever's under the playhead (meaningful only for the sequence it's read from).
function pickFrom(clips, seqForPlayhead) {
  var found = null;
  for (var s = 0; s < clips.length && !found; s++) if (clips[s].item.isSelected()) found = clips[s];
  if (!found) {
    var groups = groupByBounds(clips);
    if (groups.length === 1) found = representative(groups[0]);
  }
  if (!found && seqForPlayhead) {
    try {
      var ph = seqForPlayhead.getPlayerPosition().seconds;
      for (var p = 0; p < clips.length && !found; p++) {
        var ps = clips[p].item.start.seconds, pe = clips[p].item.end.seconds;
        if (ph >= ps && ph < pe) found = clips[p];
      }
    } catch (e) {}
  }
  return found;
}

// A sequence can nest another sequence as a single clip — e.g. an "Edits" sequence whose one video
// item is really the whole "Footage" sequence dropped in as a clip. Such an item has no media path
// (so clipsOf() correctly excludes it as "not real media") but its name matches the nested
// sequence's name, which is how Premiere represents the nesting by default. Confirmed necessary
// 2026-11-05: a sequence that's 100% nesting reads as having 0 real clips, which used to fall
// through to a coincidental whole-project guess instead of just following the actual nesting.
function nestedSequenceOf(item) {
  try {
    var seqs = app.project.sequences;
    for (var i = 0; i < seqs.numSequences; i++) if (seqs[i].name === item.name) return seqs[i];
  } catch (e) {}
  return null;
}

// The sole item across all of a sequence's video tracks, if there's exactly one — used only to
// detect "this sequence is just nesting one other sequence", not as a clip-count heuristic (that's
// groupByBounds's job). Shaped like a clipsOf() entry (minus path) so it composes with the rest.
function soleVideoItem(seq) {
  var items = videoItemsOf(seq);
  return items.length === 1 ? items[0] : null;
}

function videoItemsOf(seq) {
  var items = [];
  for (var vi = 0; vi < seq.videoTracks.numTracks; vi++) {
    var vtrack = seq.videoTracks[vi];
    for (var ci = 0; ci < vtrack.clips.numItems; ci++)
      items.push({ item: vtrack.clips[ci], trackType: "video", trackIndex: vi, ci: ci, seq: seq });
  }
  return items;
}

// A sequence that nests another one holds ONE item of it to begin with — and many pieces of it once
// a tool has cut it. Both are the same situation: this returns the pieces (ascending) when every
// video item is a piece of the same nested sequence, so a second tool run still recognises the
// sequence it is looking at. Reported 2026-11-08 after the pause/filler tool left 110 pieces.
function nestedPieces(seq) {
  var items = videoItemsOf(seq);
  if (!items.length) return null;
  var nested = nestedSequenceOf(items[0].item);
  if (!nested) return null;
  for (var i = 1; i < items.length; i++) {
    var n2 = null;
    try { n2 = String(items[i].item.name); } catch (e) { return null; }
    if (n2 !== nested.name) return null;      // something else is on the timeline too
  }
  items.sort(function (a, b) { return a.item.start.seconds - b.item.start.seconds; });
  return { nested: nested, items: items };
}

// Real frame rate of a sequence, from its own settings rather than ffprobe (needed when the source
// autocut analyzes is an audio-only export with no video stream to read fps from).
// videoFrameRate is a Time = the duration of one frame; fps = TICKS_PER_SECOND / that, in ticks.
function sequenceFps(seq) {
  try {
    var ticks = parseFloat(seq.getSettings().videoFrameRate.ticks);
    return ticks ? TICKS_PER_SECOND / ticks : 0;
  } catch (e) { return 0; }
}

// Finds a .epr export-preset file to hand to Sequence.exportAsMediaDirect(), which requires one and
// has no "use the default" option. There is no documented way to list or construct presets from
// ExtendScript, so this searches near the Premiere install for any .epr file — bounded (depth and
// directory-visit caps) so a huge app bundle can't hang Premiere. UNCONFIRMED whether this finds a
// *usable* preset (right codec/container) versus just *a* preset; if export fails downstream with a
// preset in hand, that's the next thing to fix.
// How much an export preset looks like an AUDIO-ONLY one, by its name. Nothing downstream reads
// the picture from these exports — the planner listens to the audio, and the frame rate that
// matters comes from the sequence's own settings (sequenceFps -> fps_override) — so rendering the
// video too was pure cost: 25 GB and several minutes for a 26-minute sequence, and it is what
// filled a 460 GB disk. Uncompressed first (nothing for a codec to smear before the transcriber
// hears it), then the lossy audio formats, then anything.
function audioPresetScore(name) {
  var n = String(name).toLowerCase();
  if (/wav|aiff|aif\b/.test(n)) return 3;
  if (/aac|m4a|mp3|audio[ _-]?only|\baudio\b/.test(n)) return 2;
  return 0;
}

// Just the file name: the full path to an .epr is long and the name is the part that says what it is.
function presetLabel(path) {
  var parts = String(path).split(/[\/\\]/);
  return parts[parts.length - 1] || String(path);
}

function findEprPreset() {
  var scanned = 0, maxDirs = 500, maxDepth = 7, best = null, bestScore = -1, first = null;
  try {
    if (typeof app.path !== "string" || !app.path) return { path: null, scanned: 0, reason: "app.path is unavailable" };
    var root = new Folder(app.path);
    if (!root.exists) return { path: null, scanned: 0, reason: "app.path (" + app.path + ") does not exist as a folder" };
    var stack = [{ f: root, d: 0 }];
    while (stack.length && scanned < maxDirs) {
      var cur = stack.pop();
      scanned++;
      var entries;
      try { entries = cur.f.getFiles(); } catch (e) { continue; }
      for (var i = 0; i < entries.length; i++) {
        var e = entries[i];
        if (e instanceof File && /\.epr$/i.test(e.name)) {
          if (!first) first = e.fsName;
          var score = audioPresetScore(e.name);
          if (score > bestScore) { bestScore = score; best = e.fsName; }
          if (bestScore >= 3) { stack.length = 0; break; }    // uncompressed audio: good enough
        }
        if (e instanceof Folder && cur.d < maxDepth) stack.push({ f: e, d: cur.d + 1 });
      }
    }
  } catch (e2) { return { path: null, scanned: scanned, reason: String(e2) }; }
  // Fall back to whatever turned up: a full-AV export still works, it is just slow and huge.
  if (best) return { path: best, scanned: scanned, audio: bestScore > 0 };
  if (first) return { path: first, scanned: scanned, audio: false };
  return { path: null, scanned: scanned, reason: "no .epr file found within " + maxDirs + " directories, depth " + maxDepth };
}

// The file extension a preset actually writes. Premiere will say, if it is willing; otherwise the
// preset's own name is the next best clue, and .mp4 is the long-standing default.
function exportExtensionFor(seq, preset) {
  try {
    if (typeof seq.getExportFileExtension === "function") {
      var ext = String(seq.getExportFileExtension(preset.path) || "").replace(/^\./, "");
      if (/^[A-Za-z0-9]{2,5}$/.test(ext)) return "." + ext.toLowerCase();
    }
  } catch (e) {}
  var n = String(preset.path).toLowerCase();
  if (/wav/.test(n)) return ".wav";
  if (/aiff|aif\b/.test(n)) return ".aif";
  if (/mp3/.test(n)) return ".mp3";
  if (/aac|m4a/.test(n)) return ".m4a";
  return ".mp4";
}

// Total duration of a sequence: the latest end time across every real track item on every video
// and audio track (not clipsOf(), which filters out non-media items like nested sequences or
// titles — those still occupy time and should count toward the export range).
function sequenceDuration(seq) {
  var maxEnd = 0;
  for (var vi = 0; vi < seq.videoTracks.numTracks; vi++) {
    var vtrack = seq.videoTracks[vi];
    for (var ci = 0; ci < vtrack.clips.numItems; ci++) { var e = vtrack.clips[ci].end.seconds; if (e > maxEnd) maxEnd = e; }
  }
  for (var ai = 0; ai < seq.audioTracks.numTracks; ai++) {
    var atrack = seq.audioTracks[ai];
    for (var aci = 0; aci < atrack.clips.numItems; aci++) { var e2 = atrack.clips[aci].end.seconds; if (e2 > maxEnd) maxEnd = e2; }
  }
  return maxEnd;
}

// Each export is a full-AV render of a whole sequence — gigabytes for a long one — and nothing used
// to delete them, which eventually filled the disk (2026-11-06). Everything but the export this
// pick is going to use goes, and anything touched in the last 10 minutes is left alone in case a job
// is still reading it.
function pruneOldExports(tmpDir, keepPath) {
  var cutoff = (new Date()).getTime() - 10 * 60 * 1000;
  try {
    var files = tmpDir.getFiles("autocut_export_*");
    for (var i = 0; i < files.length; i++) {
      try {
        var f = files[i];
        if (!(f instanceof File) || f.fsName === keepPath) continue;
        if (f.modified && f.modified.getTime() < cutoff) f.remove();
      } catch (e) {}
    }
  } catch (e2) {}
}

function sequenceItemCount(seq) {
  var n = 0, i;
  for (i = 0; i < seq.videoTracks.numTracks; i++) n += seq.videoTracks[i].clips.numItems;
  for (i = 0; i < seq.audioTracks.numTracks; i++) n += seq.audioTracks[i].clips.numItems;
  return n;
}

// The export is named after what the sequence IS — its name, exact length and item count — not after
// when the export ran. An unchanged sequence then exports once instead of once per pick, and because
// the service keys its transcript cache on the file path, the second pick also skips re-transcribing
// the same audio (ten minutes of it, for a talk this long). The catch: an edit that changes neither
// the length nor the item count reuses a stale export, so delete ~/.autocut/tmp to force a fresh one.
function exportKeyFor(seq, dur) {
  var safeName = String(seq.name).replace(/[^A-Za-z0-9_-]/g, "_");
  return "autocut_export_" + safeName + "_" + Math.round(dur * 1000) + "x" + sequenceItemCount(seq);
}

// An export of this exact sequence that is already on disk, whatever format it was written in.
// minBytes guards against a half-written file from an interrupted export being mistaken for a good
// one; it is a parameter because the floor that makes sense for "is a previous export reusable"
// (1 MB — any real sequence beats it) is too coarse for "did the export we just ran land somewhere".
function findExistingExport(tmpDir, key, minBytes) {
  var floor = minBytes || 1024 * 1024;
  try {
    var files = tmpDir.getFiles(key + ".*");
    for (var i = 0; i < files.length; i++)
      if (files[i] instanceof File && files[i].length > floor) return files[i].fsName;
  } catch (e) {}
  return null;
}

// Exports a sequence to a temp file via the undocumented-for-this-purpose but documented
// Sequence.exportAsMediaDirect(outputPath, presetPath, workAreaType). UNCONFIRMED end to end:
// whether the call is synchronous (assumed — Premiere scripting export calls commonly are), and
// whether findEprPreset() finds something exportAsMediaDirect actually accepts. Prefers an
// AUDIO-ONLY preset (audioPresetScore): nothing downstream reads the picture, and the fps that
// matters comes from sequenceFps(), not from the file (see autocutSelectedClipInfo) — so a video
// stream was 25 GB and minutes of encoding bought for nothing. A full-AV preset is still accepted
// as a fallback, which is why the result reports which kind actually got used.
//
// workAreaType's real enum is unconfirmed, and a wrong guess there could silently export only a
// small bracketed "work area" instead of the whole sequence. Confirmed 2026-11-06: this is exactly
// what happened — exported 3.3s of a ~1557s sequence even after explicitly calling
// setInPoint(0)/setOutPoint(dur) beforehand. Those calls (or exportAsMediaDirect's own work-area
// read) apparently only take effect on whichever sequence is currently ACTIVE, and a nested
// sequence like "Footage" normally isn't — "Edits" (what the user has open) is. So: make it active
// first, do the in/out + export work, then restore whatever was active before, in a finally so a
// mid-export failure can't leave the wrong sequence active.
function exportSequenceAudio(seq) {
  var tmpDir0 = new Folder($.getenv("HOME") + "/.autocut/tmp");
  if (!tmpDir0.exists) tmpDir0.create();
  var key = exportKeyFor(seq, sequenceDuration(seq));
  // Already exported this exact sequence, in whatever format: reuse it, and the transcript cached
  // against it with it. (1 MB floor so a half-written file from an interrupted export isn't
  // mistaken for a good one.)
  var already = findExistingExport(tmpDir0, key);
  if (already) { pruneOldExports(tmpDir0, already); return { ok: true, path: already, reused: true, preset: "(reused an existing export)" }; }

  var preset = findEprPreset();
  if (!preset.path) return { ok: false, error: "no .epr export preset found (scanned " + preset.scanned + " folder(s): " + preset.reason + ")" };
  var target = tmpDir0.fsName + "/" + key + exportExtensionFor(seq, preset);
  pruneOldExports(tmpDir0, target);
  var wasActive = app.project.activeSequence;
  try {
    try { app.project.activeSequence = seq; } catch (e) {}
    var dur = sequenceDuration(seq);
    try { seq.setInPoint(0); } catch (e) { try { seq.setInPoint("0"); } catch (e2) {} }
    try { seq.setOutPoint(dur); } catch (e) { try { seq.setOutPoint(String(dur)); } catch (e2) {} }

    // NOT Folder.temp: on macOS that resolves inside .../TemporaryItems, a per-app scratch folder
    // with ACLs that can block a *different* process (the autocut server, reading via ffprobe) from
    // opening a file Premiere itself wrote there — confirmed 2026-11-05 ("Operation not permitted").
    // ~/.autocut/ is this project's own folder (already used for the service token) and isn't
    // subject to that per-app sandboxing.
    var out = target;
    var ok;
    try { ok = seq.exportAsMediaDirect(out, preset.path, 1); }
    catch (e1) {
      try { ok = seq.exportAsMediaDirect(out, preset.path, 0); }
      catch (e2) { return { ok: false, error: "exportAsMediaDirect threw with " + (preset.audio ? "audio" : "full-AV") +
                            " preset " + preset.path + " (workAreaType 1: " + e1 + "; workAreaType 0: " + e2 +
                            "; sequence duration " + dur.toFixed(1) + "s)" }; }
    }
    if (!ok) return { ok: false, error: "exportAsMediaDirect returned false using preset " + preset.path + " (sequence duration " + dur.toFixed(1) + "s)" };
    // The extension was a guess (exportExtensionFor), and a preset is free to write its own. Look
    // for the file under any extension before calling a successful export a failure.
    if (!(new File(out)).exists) {
      var landed = findExistingExport(tmpDir0, key, 1024);
      if (!landed) return { ok: false, error: "exportAsMediaDirect reported success but nothing matching " + key +
                            ".* exists in " + tmpDir0.fsName + " (export may be asynchronous — unconfirmed; preset " +
                            presetLabel(preset.path) + ", sequence duration " + dur.toFixed(1) + "s)" };
      out = landed;   // wrote a different extension than guessed; that is fine, the key still matches
    }
    // Which preset got picked is the open question on any install but this one, so say so out loud
    // rather than leaving it to be re-derived from the file size.
    var mb = Math.round((new File(out)).length / (1024 * 1024));
    return { ok: true, path: out,
             preset: (preset.audio ? "audio preset " : "FULL-AV preset (no audio-only .epr found) ") +
                     presetLabel(preset.path) + ", " + mb + " MB" };
  } catch (e) { return { ok: false, error: String(e) + " (preset tried: " + preset.path + ")" }; }
  finally { try { app.project.activeSequence = wasActive; } catch (e3) {} }
}

// Picks a clip without requiring a fiddly click-to-select gesture: explicit selection, else the
// only clip on the timeline (linked video+audio counts as one), else the clip under the playhead —
// tried first against app.project.activeSequence (whatever Premiere currently calls active). If the
// active sequence has no real clips because it's just nesting another sequence, exports that nested
// sequence's own AV to a temp file (exportSequenceAudio — works regardless of how many clips are
// inside it, unlike an earlier version that required exactly one) and builds `found` to point at the
// NESTED CLIP ITSELF, in the active sequence — cuts get applied there, where the user is actually
// working, not inside the source sequence (confirmed wanted: 2026-11-05, cutting the nested
// "Footage" clip inside "Edits", not Footage's own content). Since the export's time axis is
// Footage's own sequence time 1:1, the nested clip's own inPoint/outPoint already give the right
// source range with no coordinate composition needed — same formula as an ordinary non-nested clip.
// The export's fps (if it even has a usable video stream) isn't trusted; sequenceFps() reads the
// real one directly from Premiere instead, passed through as an explicit fps_override to /plan so
// frame-grid snapping doesn't quietly degrade just because the file reaching ffprobe is unusual.
// If still nothing, falls back to scanning every OTHER sequence in the project: an explicit
// selection anywhere wins outright, or if exactly one other sequence has exactly one clip and
// nothing else does, that's unambiguous too — a last-resort safety net.
function autocutSelectedClipInfo() {
  try {
    var seqs = app.project.sequences;
    if (!seqs || !seqs.numSequences) return "ERR|No sequences in this project.";

    var active = app.project.activeSequence;
    var found = active ? pickFrom(clipsOf(active), active) : null;
    var nestingError = null;   // set only by failures that happen while hunting for a clip

    if (!found && active) {
      var group = nestedPieces(active);
      var lone = group ? group.items[0] : null;
      var nested = group ? group.nested : null;
      if (nested) {
        // No export here. Rendering the nested sequence is the slow part of this whole flow (a full
        // AV export of the entire sequence), and picking a clip should be instant — so the clip is
        // reported with the nested sequence's NAME instead of a path, and main.js calls
        // autocutExportNested() when the user actually commits to the cut.
        // The piece map: every piece's place on this timeline and the range of the nested sequence
        // it shows. Before any cut that is one entry; afterwards it is however many pieces the
        // previous tool left, and the panel needs it to turn a time in the exported audio into a
        // time on THIS timeline (one offset no longer does it).
        var map = [];
        for (var mi = 0; mi < group.items.length; mi++) {
          var gi = group.items[mi].item;
          map.push(gi.start.seconds.toFixed(6) + "," + gi.end.seconds.toFixed(6) + "," +
                   gi.inPoint.seconds.toFixed(6) + "," + gi.outPoint.seconds.toFixed(6));
        }
        found = { item: lone.item, path: "", trackType: lone.trackType, trackIndex: lone.trackIndex,
                  ci: lone.ci, seq: active, fpsOverride: sequenceFps(nested), nested: nested.name,
                  pieces: map.join(";") };
      }
    }

    var dump = []; // built regardless, used only if nothing is ultimately found
    if (!found) {
      var selectedAnywhere = [], nonEmpty = [];
      for (var i = 0; i < seqs.numSequences; i++) {
        var clips = clipsOf(seqs[i]);
        var sel = 0;
        for (var c = 0; c < clips.length; c++) if (clips[c].item.isSelected()) { selectedAnywhere.push(clips[c]); sel++; }
        dump.push(seqs[i].name + ": " + groupByBounds(clips).length + " clip(s) (" + clips.length + " track item(s)), " + sel + " selected" + (seqs[i] === active ? " [active]" : ""));
        if (clips.length) nonEmpty.push(clips);
      }
      if (selectedAnywhere.length === 1) found = selectedAnywhere[0];
      else if (!selectedAnywhere.length && nonEmpty.length === 1) {
        var soleGroups = groupByBounds(nonEmpty[0]);
        if (soleGroups.length === 1) found = representative(soleGroups[0]);
      }
    }

    if (!found) return "ERR|Couldn't find a clip to use." + (nestingError ? " " + nestingError + "." : "") +
                       " active=" + (active ? active.name : "(none)") + " | " + dump.join(" | ") +
                       " || Click inside the sequence's timeline (not just its tab) and select the clip.";
    var it = found.item, seq = found.seq;
    // The found clip's sequence might not be the one Premiere currently calls "active" (that's the
    // whole reason the fallback above exists). autocutCutInPlace() later re-reads
    // app.project.activeSequence independently, so make it point at the right one now — otherwise
    // the cut could silently land on a different, stale sequence.
    if (seq !== active) { try { app.project.activeSequence = seq; } catch (e) {} }
    var tStart = it.start.seconds, tEnd = it.end.seconds;

    // Companions: any OTHER track item that starts/ends at this exact sequence time — this is how a
    // linked video+audio edit shows up (two TrackItems, same bounds, different tracks). Cut the same
    // ranges on each so picture and sound stay in sync. A coincidental match just gets cut the same
    // way too, which is harmless.
    var tol = 0.001, companions = [];
    for (var cv = 0; cv < seq.videoTracks.numTracks; cv++) {
      var ctrack = seq.videoTracks[cv];
      for (var cci = 0; cci < ctrack.clips.numItems; cci++) {
        if (found.trackType === "video" && cv === found.trackIndex && cci === found.ci) continue;
        var citem = ctrack.clips[cci];
        if (Math.abs(citem.start.seconds - tStart) < tol && Math.abs(citem.end.seconds - tEnd) < tol) companions.push("video," + cv);
      }
    }
    for (var ca = 0; ca < seq.audioTracks.numTracks; ca++) {
      var catrack = seq.audioTracks[ca];
      for (var cai = 0; cai < catrack.clips.numItems; cai++) {
        if (found.trackType === "audio" && ca === found.trackIndex && cai === found.ci) continue;
        var caitem = catrack.clips[cai];
        if (Math.abs(caitem.start.seconds - tStart) < tol && Math.abs(caitem.end.seconds - tEnd) < tol) companions.push("audio," + ca);
      }
    }

    // For a nested-sequence clip, found.path is an export whose time axis already matches this
    // item's own inPoint/outPoint 1:1 (Footage-sequence time), so no special-casing needed here —
    // same formula either way.
    var fpsOverride = (found.fpsOverride !== undefined && found.fpsOverride) ? found.fpsOverride : "";
    // \x01-delimited (classic ExtendScript has no JSON). A non-empty last field means the source
    // still has to be exported — see autocutExportNested.
    return "OK|" + [found.path, found.trackType, found.trackIndex, tStart, tEnd, it.inPoint.seconds, it.outPoint.seconds,
                     companions.join(";"), fpsOverride, found.nested || "", found.pieces || ""].join("\x01");
  } catch (e) { return "ERR|" + e; }
}
// ============================================================================ cut in place
// Renders a nested sequence to a file autocut can analyse, and hands back the path. Separate from
// autocutSelectedClipInfo so the slow work happens when the user commits, not when they pick — and
// so the panel can say "rendering" while it runs. Returns "OK|<path>\x01<reused>".
function autocutExportNested(name) {
  try {
    var seqs = app.project.sequences, target = null;
    for (var i = 0; i < seqs.numSequences; i++) if (seqs[i].name === name) target = seqs[i];
    if (!target) return "ERR|there is no sequence called \"" + name + "\" in this project any more.";
    var exp = exportSequenceAudio(target);
    if (!exp.ok) return "ERR|" + exp.error;
    return "OK|" + exp.path + "\x01" + (exp.reused ? "reused" : "new") + "\x01" + (exp.preset || "");
  } catch (e) { return "ERR|" + e; }
}

// cutsPayload: "a,b;a,b;..." — cut ranges in SEQUENCE seconds, ascending, already converted from the
// source-media times in /plan's result by main.js (seqStart + (sourceTime - clipIn)).
// tracksPayload: "video,0;audio,0;..." — every track the same ranges must be cut on, in sync.
//
// Three strategies, tried in order. Every destructive step is VERIFIED against the public DOM
// before and after: a strategy that changes nothing declines and the next one runs; a strategy that
// changes something other than what it asked for aborts the whole run and says how far it got. A
// script that fails is fine. A timeline that is quietly wrong is not.
//
//   1. extract — Premiere's own Extract edit (remove a range, close the gap) driven by the
//      sequence's in/out points. One call per cut, all tracks at once so linked audio cannot drift,
//      and every surviving piece is still a trim of the original media. CONFIRMED WORKING
//      2026-11-06: 105 cuts on a 26-minute sequence, each verified. The two below are fallbacks for
//      installs where it isn't, and have never run to completion anywhere.
//   2. razor — the original design: split at both cut edges, lift the piece, ripple the gap closed.
//      razor() has never changed anything on this install, but it has never been handed a TIMECODE
//      STRING either (QE's own Time values carry .timecode, and community razor snippets pass
//      timecode), nor had the playhead parked by the documented public setPlayerPosition (earlier
//      rounds used QE's own setCTI, which could never be confirmed to do anything), nor had the
//      track targeted first. Those are the three new things it gets tried with here.
//   3. rebuild — splits nothing at all: lift the whole clip off the track, then re-place each kept
//      span as its own trimmed instance of the same project item (ProjectItem.setInPoint/setOutPoint
//      + Track.overwriteClip, both documented public DOM). This is the approach chosen 2026-11-06
//      over a render-and-swap fallback: every piece stays a re-editable trim of the original media.
//
// TEST ON A DUPLICATED SEQUENCE. These are destructive operations and a failure partway through can
// leave the timeline half-edited; the error message always says how far it got.

var SPLIT_WINNER = null; // method+argument shape that provably split a track, reused for later cuts

// Running commentary on what the edit actually did, step by step, attached to whatever comes back.
// Every round of this has been diagnosed from one error line and a pair of before/after numbers;
// the trace is cheaper than another round. Times are printed in frames as well as seconds, because
// every surprise here so far has been exactly one frame.
var TRACE = [];

function trace(msg) {
  if (TRACE.length < 600) TRACE.push(msg);
}

function fr(ctx, seconds) {
  return ctx.frame ? (seconds / ctx.frame).toFixed(2) + "f" : seconds.toFixed(3) + "s";
}

function traceDump() {
  if (!TRACE.length) return "";
  var head = TRACE.slice(0, 40), tail = TRACE.slice(-140), mid = TRACE.length - head.length - tail.length;
  var lines = (mid > 0) ? head.concat(["… " + mid + " more steps …"], tail) : TRACE;
  return "\n--- what happened, step by step ---\n" + lines.join("\n");
}

function traceMeasures(ctx, label, ms) {
  var parts = [];
  for (var i = 0; i < ms.length; i++)
    parts.push(refName(ctx.refs[i]) + ": " + ms[i].n + " item(s), ends " + ms[i].endMax.toFixed(3) +
               "s, fills " + ms[i].sum.toFixed(3) + "s");
  trace("  " + label + " " + parts.join(" | "));
}

function autocutCutInPlace(cutsPayload, tracksPayload) {
  try {
    var ctx = buildContext(cutsPayload, tracksPayload);
    if (ctx.error) return "ERR|" + ctx.error;
    SPLIT_WINNER = null;
    MOVE_RULE = null;   // re-measured per run; a stale rule is a wrong move, and a wrong move hurts
    PLACE_WINNER = null;
    SPLIT_RANGE_DEAD = false;
    TRACE = [];
    trace("sequence \"" + ctx.seq.name + "\" at " + ctx.fps.toFixed(4) + " fps (" + frameTicks(ctx) +
          " ticks/frame, " + (ctx.dropFrame ? "drop-frame" : "non-drop") + ", timecode at 0s reads \"" +
          ctx.sampleTimecode + "\"), " + ctx.cuts.length + " cut(s) on " + ctx.refs.length + " track(s)");
    traceMeasures(ctx, "before anything:", measureAll(ctx));

    // Rebuild first, as of 2026-11-07. Extract works but ripples one frame short on EVERY cut, and
    // nothing on this install can close the gap that leaves: rippleDelete is inert, remove(ripple)
    // throws, extract over empty space does nothing, setStartPosition/setEndPosition reject every
    // argument type tried, and move() only goes forwards. Rebuild never opens a gap — it lifts the
    // clip and places each kept span where it belongs — and it declines without touching anything
    // if its preconditions don't hold, which leaves extract as the fallback it used to be.
    // Only rebuild runs. extract and razor are kept for other Premiere versions but are NOT in the
    // ladder here: extract is confirmed to leave a one-frame hole on every cut that nothing on this
    // install can close, so letting it run after rebuild declines just damages the timeline for
    // nothing — which is exactly what it did on 2026-11-07, twice, after a clean rebuild rollback.
    var names = ["rebuild"];
    var runners = [rebuildStrategy];
    var declined = [], holesBefore = countGaps(ctx);
    for (var i = 0; i < runners.length; i++) {
      var before = measureAll(ctx), result;
      try { result = runners[i](ctx); }
      catch (e) { result = { ok: false, why: "threw: " + e }; }
      var after = measureAll(ctx);
      if (result.ok) {
        var msg = "cut " + ctx.cuts.length + " range(s) on " + ctx.refs.length + " track(s) [" + names[i] + "]";
        var warnings = (result.warnings || []).slice(0);
        // The edit should leave the timeline solid. This is the safety net: it catches holes on any
        // track, including one the strategy didn't look at. A strategy that already reported a
        // track's holes says so in `gapsReported`, so the same holes aren't described twice.
        // NOT a frame-grid problem — the cut times are exact frame multiples (verified 2026-11-08);
        // a hole is a piece that came out shorter than it was asked to be.
        var already = result.gapsReported || {};
        for (var g = 0; g < ctx.refs.length; g++) {
          var holes = gapsOn(ctx, ctx.refs[g]);
          if (holes.length > holesBefore[g] && !already[refName(ctx.refs[g])])
            warnings.push("left " + describeGaps(holes, ctx.frame) + " on " + refName(ctx.refs[g]) +
                          " (there were " + holesBefore[g] + " before) — a placed piece came out shorter than asked for");
        }
        if (warnings.length) msg += " — WARNING: " + warnings.join("; ");
        return "OK|" + msg + traceDump();
      }
      // A strategy only gets to decline if it provably left the timeline alone; otherwise this is
      // a half-done edit and the user needs to know before anything else touches the sequence.
      if (result.mutated || measuresDiffer(before, after))
        return "ERR|the \"" + names[i] + "\" strategy changed the timeline and then failed: " + result.why +
               " || UNDO (Cmd+Z, maybe several times) before retrying. Tracks went from " +
               describeMeasures(before) + " to " + describeMeasures(after) + "." + traceDump();
      declined.push("\"" + names[i] + "\" declined: " + result.why);
    }
    return "ERR|Nothing on the timeline was changed — no strategy could edit it. " + declined.join(" || ") +
           " || " + qeMethodDump(qeTrackOf(ctx, ctx.refs[0]), ctx.qeSeq) + traceDump();
  } catch (e) { return "ERR|" + e; }
}

// Everything the strategies share: the sequence both ways round (public DOM for reading and
// verifying, QE for mutating), the cuts, the tracks, and the frame duration every tolerance here is
// derived from.
function buildContext(cutsPayload, tracksPayload) {
  var seq = app.project.activeSequence;
  if (!seq) return { error: "No active sequence." };
  var cuts = parsePairs(cutsPayload);
  if (!cuts.length) return { error: "No cuts to make." };
  cuts.sort(function (x, y) { return x[0] - y[0]; });
  for (var c = 0; c < cuts.length; c++) {
    if (!(cuts[c][1] > cuts[c][0])) return { error: "cut " + (c + 1) + " is empty or backwards (" + cuts[c][0] + "s–" + cuts[c][1] + "s)." };
    if (c && cuts[c][0] < cuts[c - 1][1] - 0.001)
      return { error: "cut ranges overlap (" + cuts[c - 1][0].toFixed(3) + "–" + cuts[c - 1][1].toFixed(3) + "s and " +
                      cuts[c][0].toFixed(3) + "–" + cuts[c][1].toFixed(3) + "s); refusing to guess what that should mean." };
  }
  var refs = parseTracks(tracksPayload);
  if (!refs.length) return { error: "No tracks to edit." };
  app.enableQE();
  if (typeof qe === "undefined" || !qe.project) return { error: "Premiere's QE scripting bridge is unavailable (app.enableQE() failed)." };
  var qeSeq = qe.project.getActiveSequence();
  if (!qeSeq) return { error: "QE could not get the active sequence." };
  // Free to call, and the cheapest remaining explanation for razor/extract doing nothing: if they
  // act on "the current sequence" rather than on the object they were called on, this is the
  // precondition every earlier round was missing.
  try { qeSeq.makeCurrent(); } catch (e) {}

  var ctx = { seq: seq, qeSeq: qeSeq, refs: refs, cuts: cuts, fps: sequenceFps(seq) };
  ctx.frame = ctx.fps ? 1 / ctx.fps : 0.04;
  // Drop-frame or not, taken from Premiere's own formatting rather than guessed from the frame rate
  // (29.97 can be either). Only matters for timecodes this code has to build itself.
  var sample = parkPlayhead(ctx, 0);
  ctx.dropFrame = !!(sample.timecode && sample.timecode.indexOf(";") >= 0);
  ctx.sampleTimecode = sample.timecode || "(unreadable)";
  for (var t = 0; t < refs.length; t++) {
    if (refs[t].type !== "video" && refs[t].type !== "audio") return { error: "unknown track type \"" + refs[t].type + "\"." };
    if (!publicTrackOf(ctx, refs[t])) return { error: "there is no " + refName(refs[t]) + " in \"" + seq.name + "\"." };
    if (!qeTrackOf(ctx, refs[t])) return { error: "QE has no " + refName(refs[t]) + "." };
  }
  snapCutsToEnds(ctx);
  return ctx;
}

// Never leave a sliver at either end. A cut that stops one frame short of where the content ends
// leaves Extract a single orphan frame to ripple, and it handled that inconsistently across tracks
// — confirmed 2026-11-07 on a real run: video lost 5 frames of content, audio 4, and a hole was left
// behind, which `measuredShrink` caught and aborted on. The cut times are computed from the source
// media's duration, which needn't agree with the sequence's to the frame, so a sliver like that is a
// geometry artifact rather than something the plan asked for; swallowing it removes one more frame
// of material that was already inside the cut's own trailing silence.
function snapCutsToEnds(ctx) {
  var slack = 1.5 * ctx.frame, contentEnd = 0, m = measureAll(ctx), i;
  for (i = 0; i < m.length; i++) if (m[i].endMax > contentEnd) contentEnd = m[i].endMax;
  var last = ctx.cuts.length - 1;
  if (contentEnd > 0 && ctx.cuts[last][1] < contentEnd && contentEnd - ctx.cuts[last][1] < slack)
    ctx.cuts[last][1] = contentEnd;
  if (ctx.cuts[0][0] > 0 && ctx.cuts[0][0] < slack)
    ctx.cuts[0][0] = 0;
}

function refName(ref) { return ref.type + " track " + ref.index; }
// Audio and video fail differently at a seam, so the warnings distinguish them: video rounds to
// frames, audio to samples, and a hole on one is a black frame while on the other it is silence.
function isAudioRef(ref) { return String(ref.type) === "audio"; }

function countGaps(ctx) {
  var out = [];
  for (var i = 0; i < ctx.refs.length; i++) out.push(gapsOn(ctx, ctx.refs[i]).length);
  return out;
}

function publicTrackOf(ctx, ref) {
  try { return ref.type === "audio" ? ctx.seq.audioTracks[ref.index] : ctx.seq.videoTracks[ref.index]; }
  catch (e) { return null; }
}

function qeTrackOf(ctx, ref) {
  try { return ref.type === "audio" ? ctx.qeSeq.getAudioTrackAt(ref.index) : ctx.qeSeq.getVideoTrackAt(ref.index); }
  catch (e) { return null; }
}

function parsePairs(s) {
  var out = [], items = s ? String(s).split(";") : [];
  for (var i = 0; i < items.length; i++) {
    if (!items[i]) continue;
    var p = items[i].split(",");
    out.push([parseFloat(p[0]), parseFloat(p[1])]);
  }
  return out;
}

function parseTracks(s) {
  var out = [], items = s ? String(s).split(";") : [];
  for (var i = 0; i < items.length; i++) {
    if (!items[i]) continue;
    var p = items[i].split(",");
    out.push({ type: p[0], index: parseInt(p[1], 10) });
  }
  return out;
}

// ------------------------------------------------------------------ measuring what actually changed
// Public-DOM snapshot of each track being edited: how many real items it holds, where the last one
// ends, and how much time they fill. The public `clips` collection lists only real items (QE's
// numItems counts Empty gaps too), which makes these three numbers the cheapest honest answer to
// "did that call do anything, and was it what we asked for".
function measureAll(ctx) {
  var out = [];
  for (var i = 0; i < ctx.refs.length; i++) {
    var track = publicTrackOf(ctx, ctx.refs[i]), n = 0, endMax = 0, sum = 0;
    try {
      n = track.clips.numItems;
      for (var c = 0; c < n; c++) {
        var it = track.clips[c], s = it.start.seconds, e = it.end.seconds;
        if (e > endMax) endMax = e;
        sum += e - s;
      }
    } catch (e2) {}
    out.push({ n: n, endMax: endMax, sum: sum });
  }
  return out;
}

function measuresDiffer(a, b) {
  if (a.length !== b.length) return true;
  for (var i = 0; i < a.length; i++)
    if (a[i].n !== b[i].n || Math.abs(a[i].endMax - b[i].endMax) > 0.002 || Math.abs(a[i].sum - b[i].sum) > 0.002) return true;
  return false;
}

function describeMeasures(ms) {
  var parts = [];
  for (var i = 0; i < ms.length; i++)
    parts.push(ms[i].n + " item(s) ending " + ms[i].endMax.toFixed(3) + "s, " + ms[i].sum.toFixed(3) + "s filled");
  return "[" + parts.join(" | ") + "]";
}

// How much time a ripple removal actually took off the tracks, or `bad` if they disagree about it.
// Every track being edited must lose exactly the same amount (or be untouched, if its content ended
// before the cut): two tracks losing different amounts IS picture and sound drifting apart, which
// is the one result that must never pass unnoticed here.
function measuredShrink(ctx, before, after, tol) {
  tol = tol || Math.max(0.002, 0.4 * ctx.frame);
  var seen = null, hole = 0;
  for (var i = 0; i < before.length; i++) {
    var dSum = before[i].sum - after[i].sum, dEnd = before[i].endMax - after[i].endMax;
    if (Math.abs(dSum) < tol && Math.abs(dEnd) < tol) continue;
    // More content gone than length: the ripple fell short and left a hole. Recoverable, and told
    // apart from the opposite case, which means the timeline shrank without giving the content up.
    if (dSum - dEnd > tol) hole = Math.max(hole, dSum - dEnd);
    else if (dEnd - dSum > tol)
      return { bad: "track " + i + " got " + dEnd.toFixed(3) + "s shorter but only lost " + dSum.toFixed(3) + "s of content" };
    if (seen === null) seen = dSum;
    else if (Math.abs(seen - dSum) > tol)
      return { bad: "the tracks lost different amounts (" + seen.toFixed(3) + "s vs " + dSum.toFixed(3) +
               "s) — picture and sound would no longer line up" };
  }
  return { shrink: seen === null ? 0 : seen, hole: hole };
}

// Closes a hole the ripple left behind. Not with extract: confirmed 2026-11-07 that extract over a
// range holding only empty space changes nothing at all. QE track items have `rippleDelete`, which
// is exactly this operation and which the reflection dump turned up long before anything used it;
// the remove(ripple, …) shapes are the fallback. Done per track, because a gap belongs to a track,
// and verified per track: it has to get shorter by the gap's length while losing no content.
function healHole(ctx, near, tol) {
  var closed = 0;
  for (var i = 0; i < ctx.refs.length; i++) {
    var hs = gapsOn(ctx, ctx.refs[i]), gap = null;
    for (var h = 0; h < hs.length; h++) if (Math.abs(hs[h].at - near) < 0.75) gap = hs[h];
    if (!gap) continue;                     // this track didn't get one
    var err = rippleOutGap(ctx, i, gap, tol);
    if (err) return err;
    closed++;
  }
  return closed ? null : "no gap found within 0.75s of " + near.toFixed(3) + "s";
}

// Closing the gap, now that the semantics are known. Removing it is out: `rippleDelete()` does
// nothing on an Empty item and every `remove(ripple, …)` shape throws (confirmed 2026-11-07). What
// works is moving the piece after the gap back over it — and **QE TrackItem.move takes an ABSOLUTE
// position in TICKS**, learned the hard way in the same session: a negative delta passed as a ticks
// string was read as an absolute position, clamped to 0, and overwrote 2.769 s of the clip in front
// of it. So absolute ticks only below — never a delta, and never seconds, since a seconds value
// read as ticks is essentially 0 and does exactly that damage again.
function rippleOutGap(ctx, refIndex, gap, tol) {
  var ref = ctx.refs[refIndex], guard = 0;
  // Moving the piece after a gap just pushes the gap along to the next join when the track is
  // already in pieces, so keep going until this track is solid from the cut rightwards.
  while (guard++ < 64) {
    var hs = gapsOn(ctx, ref), g = null;
    for (var h = 0; h < hs.length; h++)
      if (hs[h].at >= gap.at - tol && Math.abs(hs[h].len - gap.len) <= tol && (g === null || hs[h].at < g.at)) g = hs[h];
    if (!g) return null;
    var err = slideBack(ctx, refIndex, g, tol);
    if (err) return err;
  }
  return "still finding gaps on " + refName(ref) + " after 64 moves — giving up rather than looping";
}

// What `move` actually does with its argument, solved rather than guessed. Two facts from
// 2026-11-07, neither of which fits ticks, seconds or frames: a negative value put the piece at 0
// (overwriting 2.769 s of the clip in front of it), and 394627064832000 — an exact tick value for
// 1553.552 s — landed it at 35353.552 s, exactly 33800 s off. So the unit is unknown, and guessing
// it again is how content gets destroyed.
//
// Instead: probe twice with values that land the piece PAST THE END OF THE TRACK, where there is
// nothing to overwrite, and watch where it goes. Two probes from two different positions separate
// "absolute position" from "delta" and give the scale either way; the rule is then used to compute
// the one value that lands the piece exactly on the gap, and cached for every later gap.
var MOVE_RULE = null;   // {absolute: bool, unit: <argument units per second>}

// A QE track item's own `.start` is STALE after a move — confirmed 2026-11-07, where it still read
// the old position while the public DOM showed the piece had gone to 68028 s. Everything here reads
// positions from the public DOM instead.
function pieceAt(ctx, ref, approxStart) {
  var track = publicTrackOf(ctx, ref), best = null;
  try {
    for (var i = 0; i < track.clips.numItems; i++) {
      var c = track.clips[i];
      if (best === null || Math.abs(c.start.seconds - approxStart) < Math.abs(best.start.seconds - approxStart)) best = c;
    }
  } catch (e) {}
  return best;
}


// Timecode for an instant. Premiere's own is preferred — park the playhead and read it back, which
// is exact and already handles drop-frame — but the playhead will not go past the end of the
// content, which is exactly where the probes need to aim, so there is a constructed fallback.
function timecodeFor(ctx, atSeconds) {
  var park = parkPlayhead(ctx, atSeconds);
  if (park.timecode && park.moved && (park.cti === null || Math.abs(park.cti - atSeconds) < 0.05))
    return { tc: park.timecode, from: "Premiere" };
  return { tc: buildTimecode(ctx, atSeconds, ctx.dropFrame), from: "computed" };
}

function pad2(n) { return (n < 10 ? "0" : "") + n; }

// HH:MM:SS:FF, drop-frame when the sequence is (two frames skipped at the top of every minute bar
// every tenth, which is why the timecode tracks wall clock at 29.97).
function buildTimecode(ctx, atSeconds, drop) {
  // Never from a negative: a negative seconds value produced "0-2;0-42;0-54;0-1", which Premiere
  // parsed as roughly zero and used to dump a piece on the start of the timeline (2026-11-07).
  // Premiere has no backwards form: "-00;10;00;00" parses as about zero, so callers cannot go left.
  if (!(atSeconds >= 0)) atSeconds = 0;
  var fps = ctx.fps || 30, nominal = Math.round(fps), f = Math.round(atSeconds * fps), sep = drop ? ";" : ":";
  if (drop) {
    var dropped = Math.round(fps * 0.0666667), per10 = Math.round(fps * 600), perMin = nominal * 60 - dropped;
    var tens = Math.floor(f / per10), rest = f % per10;
    f += dropped * 9 * tens;
    if (rest > dropped) f += dropped * Math.floor((rest - dropped) / perMin);
  }
  return pad2(Math.floor(f / (nominal * 3600)) % 24) + sep + pad2(Math.floor(f / (nominal * 60)) % 60) + sep +
         pad2(Math.floor(f / nominal) % 60) + sep + pad2(f % nominal);
}

// Finds a way to PLACE a piece at a given time, using the piece itself as the test subject parked
// far to the right of anything real, where a probe cannot overwrite content.
//
// What is already known (2026-11-07, measured): `move(timecode)` is a clean DELTA — asked for
// 2556.255 s, moved 2556.254 s; asked 3556.255 s, moved 3556.253 s. Numeric arguments are not
// retried: two tick values differing by 1000 s produced the identical move and shared only their
// last nine decimal digits, which is a timecode parser truncating overflowed fields.
//
// But a delta cannot move a piece LEFT, which is the only direction that closes a gap, and a
// negative timecode fed to the builder produced garbage ("0-2;0-42;0-54;0-1") that parsed as about
// zero and dumped the piece on the start of the timeline. So absolute setters are tried first:
// `setStartPosition` is on every QE track item and is the natural one. Negative deltas are the last
// resort, because if the parse fails that way it destroys content rather than failing.
function learnPlacementRule(ctx, refIndex, item, safeFrom, was, len) {
  trace("    calibrating placement: piece is " + len.toFixed(3) + "s long, starting at " + was.toFixed(3) + "s");
  var t1 = safeFrom + 1000, t2 = safeFrom + 2000, at = was;

  // 1. absolute setters, aimed past the end of the track
  var setters = ["setStartPosition", "setEndPosition"];
  for (var i = 0; i < setters.length; i++) {
    var name = setters[i];
    if (typeof item[name] !== "function") { trace("      no " + name + "() on this item"); continue; }
    // Strings were rejected outright ("Illegal Parameter type", 2026-11-07), so numbers are in the
    // list too. All of these are probed far to the right first, where a wrong answer is harmless.
    var forms = [{ kind: "ticks number", of: function (sec) { return snapTicks(ctx, sec); } },
                 { kind: "seconds number", of: function (sec) { return sec; } },
                 { kind: "frames number", of: function (sec) { return Math.round(sec * ctx.fps); } },
                 { kind: "timecode", of: function (sec) { return timecodeFor(ctx, sec).tc; } },
                 { kind: "ticks string", of: function (sec) { return String(snapTicks(ctx, sec)); } }];
    for (var f = 0; f < forms.length; f++) {
      var want1 = (name === "setEndPosition") ? t1 + len : t1;
      var p1 = placeProbe(ctx, refIndex, item, name, forms[f].of(want1), at, len, name === "setEndPosition");
      trace("      " + name + "(" + forms[f].kind + " for " + want1.toFixed(1) + "s) -> " +
            (p1.why ? "FAILED: " + p1.why : "piece start now " + p1.to.toFixed(3) + "s"));
      if (p1.why) continue;
      at = p1.to;
      var want2 = (name === "setEndPosition") ? t2 + len : t2;
      var p2 = placeProbe(ctx, refIndex, item, name, forms[f].of(want2), at, len, name === "setEndPosition");
      trace("      " + name + "(" + forms[f].kind + " for " + want2.toFixed(1) + "s) -> " +
            (p2.why ? "FAILED: " + p2.why : "piece start now " + p2.to.toFixed(3) + "s"));
      if (p2.why) { continue; }
      at = p2.to;
      var tol = Math.max(0.05, 2 * ctx.frame);
      if (Math.abs(p1.to - t1) < tol && Math.abs(p2.to - t2) < tol) {
        MOVE_RULE = { how: name, form: forms[f].kind, absolute: true, endBased: name === "setEndPosition", len: len };
        trace("      -> " + name + " places a piece ABSOLUTELY, in " + forms[f].kind);
        return null;
      }
    }
  }

  // No negative-timecode delta. It was tried twice and destroyed content both times: Premiere
  // parses "-00;10;00;00" as about zero and drops the piece on the start of the timeline.
  return "nothing can place a piece at a given time on this install: setStartPosition and " +
         "setEndPosition reject every argument type tried, and move() is a forwards-only delta";
}

function placeProbe(ctx, refIndex, item, method, arg, was, len, endBased) {
  var before = measureAll(ctx);
  try { item[method](arg); } catch (e) { return { why: method + "(\"" + arg + "\") threw: " + e }; }
  var after = measureAll(ctx);
  if (Math.abs(before[refIndex].sum - after[refIndex].sum) > 0.01)
    return { why: "it overwrote something — content went from " + before[refIndex].sum.toFixed(3) + "s to " +
                  after[refIndex].sum.toFixed(3) + "s" };
  var to = after[refIndex].endMax - len;
  if (Math.abs(to - was) < 0.001) return { why: "the piece did not move" };
  return { to: to };
}

function moveItemTo(ctx, refIndex, item, target, at, len) {
  var arg, label;
  if (MOVE_RULE.absolute) {
    var want = MOVE_RULE.endBased ? target + len : target;
    arg = (MOVE_RULE.form === "timecode") ? timecodeFor(ctx, want).tc : String(snapTicks(ctx, want));
    label = MOVE_RULE.how + "(\"" + arg + "\")";
  } else if (target > at) {
    arg = timecodeFor(ctx, target - at).tc;      // forwards only; see negativeTimecode's warning
    label = "move(\"" + arg + "\")";
  } else {
    return "the piece has to move backwards to " + target.toFixed(3) + "s and move() only goes forwards";
  }
  trace("    placing the piece at " + target.toFixed(3) + "s via " + label);
  try { item[MOVE_RULE.how](arg); } catch (e) { return label + " threw: " + e; }
  var now = pieceAt(ctx, ctx.refs[refIndex], target);
  if (!now || Math.abs(now.start.seconds - target) > 0.002)
    return "aimed the piece at " + target.toFixed(3) + "s via " + label + " but it landed at " +
           (now ? now.start.seconds.toFixed(3) + "s" : "an unreadable position");
  return null;
}

function slideBack(ctx, refIndex, gap, tol) {
  var ref = ctx.refs[refIndex], qeTrack = qeTrackOf(ctx, ref);
  var idx = qeIndexAt(qeTrack, gap.at + gap.len + Math.min(0.004, gap.len / 4), 0.001);
  if (idx < 0) return "QE sees no item just after the gap at " + gap.at.toFixed(3) + "s on " + refName(ref) +
                      " — QE items: " + qeItemsSummary(qeTrack);
  var item = qeTrack.getItemAt(idx), before = measureAll(ctx);
  var pub = pieceAt(ctx, ref, gap.at + gap.len);
  if (!pub) return "the public DOM sees no piece after the gap at " + gap.at.toFixed(3) + "s on " + refName(ref);
  var pieceLen = pub.end.seconds - pub.start.seconds;
  if (!MOVE_RULE) {
    var learned = learnPlacementRule(ctx, refIndex, item, before[refIndex].endMax, pub.start.seconds, pieceLen);
    if (learned) return learned;
  }
  var failed = moveItemTo(ctx, refIndex, item, gap.at, pub.start.seconds, pieceLen);
  if (failed) return failed;
  var after = measureAll(ctx);
  var dSum = before[refIndex].sum - after[refIndex].sum, dEnd = before[refIndex].endMax - after[refIndex].endMax;
  if (Math.abs(dSum) > tol || Math.abs(dEnd - gap.len) > tol)
    return "the piece landed on the gap but the track came out wrong: " + dSum.toFixed(3) + "s of content and " +
           dEnd.toFixed(3) + "s of length changed, wanted 0s and " + gap.len.toFixed(3) + "s";
  return null;
}

// The same measurement against an expected length, for the fallback strategies.
function shrinkVerdict(ctx, before, after, len) {
  var m = measuredShrink(ctx, before, after);
  if (m.bad) return { verdict: "wrong", detail: m.bad };
  if (!m.shrink) return { verdict: "none" };
  if (Math.abs(m.shrink - len) <= Math.max(0.002, 0.4 * ctx.frame)) return { verdict: "ok" };
  return { verdict: "wrong", detail: "removed " + m.shrink.toFixed(3) + "s, expected " + len.toFixed(3) + "s" };
}

// Premiere's TICKS_PER_SECOND divides exactly by every real frame rate (that is the point of it), so
// a frame boundary is a whole number of ticks and an edit point can be named with no rounding error
// at all. Seconds cannot do that: the cut times arrive as decimal strings, and a value a hair below
// a boundary lands a whole frame early if Premiere floors it — which is exactly what eating the last
// frame of the clip in front of a cut, and leaving a one-frame hole behind it, looks like (reported
// 2026-11-06). So the frame is picked here in integer ticks.
function frameTicks(ctx) { return ctx.fps ? Math.round(TICKS_PER_SECOND / ctx.fps) : 0; }

function snapTicks(ctx, seconds) {
  var ft = frameTicks(ctx), ticks = seconds * TICKS_PER_SECOND;
  return ft ? Math.round(ticks / ft) * ft : Math.round(ticks);
}

// Any hole between consecutive items on a track. Extract is supposed to close the gap it makes, so
// this is here to prove it did rather than assume it: holes are reported, never silently closed.
function gapsOn(ctx, ref) {
  var track = publicTrackOf(ctx, ref), items = [], holes = [], i;
  try {
    for (i = 0; i < track.clips.numItems; i++) items.push([track.clips[i].start.seconds, track.clips[i].end.seconds]);
  } catch (e) { return holes; }
  items.sort(function (x, y) { return x[0] - y[0]; });
  for (i = 1; i < items.length; i++)
    if (items[i][0] - items[i - 1][1] > 0.001) holes.push({ at: items[i - 1][1], len: items[i][0] - items[i - 1][1] });
  return holes;
}

function describeGaps(holes, frame) {
  var total = 0, parts = [];
  for (var i = 0; i < holes.length; i++) {
    total += holes[i].len;
    if (i < 3) parts.push(holes[i].len.toFixed(3) + "s at " + holes[i].at.toFixed(2) + "s");
  }
  return holes.length + " hole(s) totalling " + total.toFixed(2) + "s (" +
         (frame ? (total / frame).toFixed(1) + " frames; " : "") + parts.join(", ") +
         (holes.length > 3 ? ", …" : "") + ")";
}

function itemCovering(track, t) {
  try {
    for (var i = 0; i < track.clips.numItems; i++) {
      var c = track.clips[i];
      if (t >= c.start.seconds && t < c.end.seconds) return c;
    }
  } catch (e) {}
  return null;
}

// Where the next real item after `after` starts, or null if nothing follows — used both to tell a
// trailing gap (nothing to close) from a real one, and to catch a removal that rippled when it was
// asked not to.
function nextItemStart(track, after) {
  var best = null;
  try {
    for (var i = 0; i < track.clips.numItems; i++) {
      var s = track.clips[i].start.seconds;
      if (s > after + 0.001 && (best === null || s < best)) best = s;
    }
  } catch (e) {}
  return best;
}

// --------------------------------------------------------------------------- time, spelled out
// A time read back from an undocumented (or inconsistently documented) call can be a QE Time, a
// public Time, seconds, or a string of ticks. Ticks run ~2.5e11 to the second, so a bare number
// that large is never seconds — that's the only ambiguity worth resolving.
function anySeconds(v) {
  var s = qeSeconds(v);
  if (s === null) return null;
  return Math.abs(s) > 1e6 ? s / TICKS_PER_SECOND : s;
}

// A standard public-DOM Time object, matching the shape every QE Time value read back here has.
function makeTime(atSeconds) {
  try { var t = new Time(); t.seconds = atSeconds; return t; } catch (e) { return null; }
}

// Parks the playhead at an exact instant and reports what Premiere then says the current time is.
// Two jobs: it's the precondition for razor-style methods that cut at the playhead rather than at a
// time they're given, and it's where the timecode STRING for that instant comes from — read back
// from Premiere instead of computed here, because drop-frame timecode arithmetic is easy to get
// wrong by a frame and this project doesn't accept being off by a frame.
// setPlayerPosition (public, documented, ticks as a string) is tried before QE's own setCTI, which
// earlier rounds used and could never confirm had done anything.
function parkPlayhead(ctx, atSeconds) {
  var ticks = Math.round(atSeconds * TICKS_PER_SECOND), t = makeTime(atSeconds), ways = [];
  ways.push(function () { ctx.seq.setPlayerPosition(String(ticks)); });
  ways.push(function () { ctx.seq.setPlayerPosition(ticks); });
  if (t) ways.push(function () { ctx.seq.setPlayerPosition(t); });
  ways.push(function () { ctx.qeSeq.setCTI(String(ticks)); });
  ways.push(function () { ctx.qeSeq.setCTI(ticks); });
  ways.push(function () { ctx.qeSeq.setCTI(atSeconds); });

  var at = null;
  for (var i = 0; i < ways.length; i++) {
    try { ways[i](); } catch (e) { continue; }
    at = readPlayhead(ctx);
    if (at !== null && Math.abs(at - atSeconds) < 0.002) break;
  }
  var cti = null, tc = null;
  try { cti = anySeconds(ctx.qeSeq.CTI); } catch (e2) {}
  try { if (ctx.qeSeq.CTI && typeof ctx.qeSeq.CTI.timecode === "string") tc = ctx.qeSeq.CTI.timecode; } catch (e3) {}
  return { moved: at !== null && Math.abs(at - atSeconds) < 0.002, at: at, cti: cti, timecode: tc, want: atSeconds };
}

function readPlayhead(ctx) {
  try { var p = anySeconds(ctx.seq.getPlayerPosition()); if (p !== null) return p; } catch (e) {}
  try { return anySeconds(ctx.qeSeq.CTI); } catch (e2) {}
  return null;
}

function describePark(park) {
  return "asked for " + park.want.toFixed(3) + "s, playhead now " + (park.at === null ? "unreadable" : park.at.toFixed(3) + "s") +
         (park.moved ? "" : " (DID NOT MOVE)") +
         ", QE CTI " + (park.cti === null ? "unreadable" : park.cti.toFixed(3) + "s") +
         ", QE timecode " + (park.timecode ? "\"" + park.timecode + "\"" : "unreadable");
}

// Every plausible spelling of "a time" for an undocumented QE method, best guess first. The
// timecode string is the shape no earlier round tried, and it's only offered when the playhead
// provably landed where it was asked — a timecode for the wrong instant would cut in the wrong
// place, which is worse than not cutting.
function timeArgs(ctx, atSeconds) {
  var ticks = Math.round(atSeconds * TICKS_PER_SECOND), args = [];
  var park = parkPlayhead(ctx, atSeconds);
  if (park.timecode && park.moved && (park.cti === null || Math.abs(park.cti - atSeconds) < 0.05))
    args.push({ kind: "timecode", label: "timecode \"" + park.timecode + "\"", value: park.timecode });
  args.push({ kind: "ticks-string", label: "ticks \"" + ticks + "\"", value: String(ticks) });
  args.push({ kind: "ticks", label: "ticks " + ticks, value: ticks });
  args.push({ kind: "seconds", label: "seconds " + atSeconds.toFixed(3), value: atSeconds });
  args.push({ kind: "seconds-string", label: "seconds \"" + atSeconds.toFixed(6) + "\"", value: atSeconds.toFixed(6) });
  if (ctx.fps) {
    var frames = Math.round(atSeconds * ctx.fps);
    args.push({ kind: "frames", label: "frames " + frames, value: frames });
    args.push({ kind: "frames-string", label: "frames \"" + frames + "\"", value: String(frames) });
  }
  var t = makeTime(atSeconds);
  if (t) args.push({ kind: "Time", label: "a Time object", value: t });
  return { args: args, park: park };
}

// Closures over loop variables would all capture the last iteration's values, hence the factory.
function makeCall(label, target, name, a, b) {
  return { label: label, run: function () { target[name](a, b); } };
}

// ------------------------------------------------------------------ strategy 1: Extract edit
// Premiere's own Extract (remove the in/out range and close the gap) via the QE sequence. Fewest
// destructive operations of anything here — one call per cut, every track at once, so picture and
// sound can't come out of sync — and the surviving pieces stay trims of the original media.
//
// Gated twice, because extract() takes no range of its own:
//   - the in/out points must be settable AND read back as the range we want. Calling extract() with
//     an unknown range set is how you accidentally extract an entire sequence.
//   - every real item in the sequence must be on a track we were asked to cut. Extract is
//     sequence-wide and depends on track targeting, so with unrelated clips on other tracks its
//     blast radius isn't something this code can predict.
function extractStrategy(ctx) {
  if (typeof ctx.qeSeq.extract !== "function") return { ok: false, why: "the QE sequence has no extract() on this install" };
  var stray = strayTracks(ctx);
  if (stray) return { ok: false, why: stray + ", and Extract works sequence-wide — it could ripple clips this cut has nothing to do with" };

  var savedTargets = targetTracks(ctx), warnings = [];
  // outBias: Premiere's out point may or may not include the frame it sits on, and which one it is
  // can't be looked up. Rather than guess, the first cut measures what was really removed and the
  // rest are corrected — see below.
  var outBias = 0, frame = ctx.frame, holesHealed = 0;
  try {
    // Last cut first: a ripple only moves what comes after it, so working backwards leaves every
    // remaining (earlier) cut time still valid. Ascending would need each one re-offset.
    for (var i = ctx.cuts.length - 1; i >= 0; i--) {
      var a = ctx.cuts[i][0], b = ctx.cuts[i][1], len = b - a, first = (i === ctx.cuts.length - 1);
      var gate = setSequenceInOut(ctx, a, b, outBias);
      if (!gate.ok)
        return { ok: false, mutated: !first, why: "could not set the sequence in/out points to " + a.toFixed(3) + "–" + b.toFixed(3) +
                 "s on the frame grid and read them back (" + gate.why + ") — not calling extract() without knowing what range it would act on" };

      var before = measureAll(ctx), tried = [], m, j;
      trace("cut " + (i + 1) + "/" + ctx.cuts.length + ": " + a.toFixed(3) + "–" + b.toFixed(3) + "s (" +
            fr(ctx, len) + (outBias ? ", out biased " + fr(ctx, outBias) : "") + ")");
      // A cut that runs to the end of the content is the one place where the tracks are allowed to
      // disagree about how much they lost. The rule exists to protect SYNC, and sync is about the
      // material that follows a cut: when nothing follows, a frame of difference is two tracks
      // ending a frame apart, not picture drifting away from sound. Premiere really does do this —
      // confirmed 2026-11-07, video trimmed 6 frames where audio trimmed 5 — and refusing to finish
      // the job over a cosmetic tail would be the wrong trade.
      var contentEnd = 0;
      for (j = 0; j < before.length; j++) if (before[j].endMax > contentEnd) contentEnd = before[j].endMax;
      var atEnd = contentEnd > 0 && b >= contentEnd - 1.5 * frame;
      var tol = atEnd ? 1.5 * frame : Math.max(0.002, 0.4 * frame);
      try { ctx.qeSeq.extract(); } catch (e) { tried.push("extract() threw: " + e); }
      m = measuredShrink(ctx, before, measureAll(ctx), tol);
      if (!m.bad && !m.shrink) {
        // Fallback in case this build wants the range passed in rather than set beforehand. Same
        // strict verification: a wrong-shaped call that does something unexpected aborts the run.
        var ta = timeArgs(ctx, a).args, tb = timeArgs(ctx, b).args;
        for (var k = 0; k < ta.length; k++) {
          try { ctx.qeSeq.extract(ta[k].value, tb[k].value); } catch (e2) { tried.push("extract(" + ta[k].kind + ") threw: " + e2); continue; }
          m = measuredShrink(ctx, before, measureAll(ctx), tol);
          if (m.bad || m.shrink) { tried.push("extract(" + ta[k].label + ") did something"); break; }
        }
      }
      var where = " [cut " + (i + 1) + "/" + ctx.cuts.length + " " + a.toFixed(3) + "–" + b.toFixed(3) +
                  "s, in/out set by way " + gate.way + "]";
      var afterM = measureAll(ctx);
      for (j = 0; j < before.length; j++)
        trace("  " + refName(ctx.refs[j]) + ": content -" + fr(ctx, before[j].sum - afterM[j].sum) +
              ", length -" + fr(ctx, before[j].endMax - afterM[j].endMax) +
              ", items " + before[j].n + "->" + afterM[j].n + " (asked for -" + fr(ctx, len) + " of both)");
      if (m.bad)
        return { ok: false, mutated: true, why: "extract() did something to the tracks that doesn't match the edit: " +
                 m.bad + where };
      if (!m.shrink)
        return { ok: false, mutated: !first, why: "extract() did nothing with the in/out points verifiably set" + where +
                 (tried.length ? " (" + tried.join("; ") + ")" : "") };
      if (m.hole) {
        trace("  hole of " + fr(ctx, m.hole) + " left behind; closing it");
        for (j = 0; j < ctx.refs.length; j++) {
          var hs = gapsOn(ctx, ctx.refs[j]);
          for (var hh = 0; hh < hs.length && hh < 4; hh++)
            trace("    gap on " + refName(ctx.refs[j]) + ": " + fr(ctx, hs[hh].len) + " at " + hs[hh].at.toFixed(3) + "s");
        }
        // The ripple fell short. Rather than abort over one frame, close the hole with the same
        // primitive and verify that it went; only give up if that can't be made to work.
        var healFailed = healHole(ctx, a, Math.max(0.002, 0.4 * frame));
        if (healFailed)
          return { ok: false, mutated: true, why: "extract() left a " + (frame ? (m.hole / frame).toFixed(1) + "-frame" : m.hole.toFixed(3) + "s") +
                   " hole at " + a.toFixed(3) + "s and it could not be closed: " + healFailed + where };
        holesHealed++;
      }

      if (atEnd) {
        // Relaxed about the tracks agreeing with each OTHER, not about the amount removed.
        if (Math.abs(m.shrink - len) > tol)
          return { ok: false, mutated: true, why: "the cut at the end of the sequence removed " + m.shrink.toFixed(3) +
                   "s where " + len.toFixed(3) + "s was asked for" };
        var spread = 0, nowM = measureAll(ctx);
        for (j = 0; j < before.length; j++) {
          var d = Math.abs((before[j].sum - nowM[j].sum) - len);
          if (d > spread) spread = d;
        }
        if (frame && spread > 0.4 * frame)
          warnings.push("on the last cut Premiere trimmed the tracks " + (spread / frame).toFixed(0) +
                        " frame(s) apart at the very end of the sequence; nothing follows it, so nothing is out " +
                        "of sync, but the tail is ragged by that much");
        continue;
      }
      var off = m.shrink - len;
      if (Math.abs(off) > tol) {
        // One frame too much means the out point includes the frame it sits on. Correct the rest of
        // the cuts rather than stopping — but say so, because this first cut took that frame.
        if (frame && Math.abs(off - frame) <= tol && !outBias) {
          outBias = -frame;
          warnings.push("Premiere's out point includes its own frame here, so the cut at " +
                        a.toFixed(2) + "–" + b.toFixed(2) + "s took one frame more than planned; the remaining " +
                        i + " were corrected. Check that one cut.");
        } else {
          return { ok: false, mutated: true, why: "extract() removed " + m.shrink.toFixed(3) + "s for cut " + (i + 1) + "/" +
                   ctx.cuts.length + " (" + a.toFixed(3) + "–" + b.toFixed(3) + "s), which asked for " + len.toFixed(3) + "s" +
                   (frame ? " — that's " + (off / frame).toFixed(2) + " frames out" : "") };
        }
      }
    }
    if (holesHealed)
      warnings.push("the ripple fell a frame short on " + holesHealed + " cut(s) and the gap was closed afterwards");
    return { ok: true, warnings: warnings };
  } finally {
    restoreTargeting(ctx, savedTargets);
    clearSequenceInOut(ctx);
  }
}

// Tracks holding clips that this cut wasn't asked to touch.
function strayTracks(ctx) {
  var tracked = {}, found = [];
  for (var i = 0; i < ctx.refs.length; i++) tracked[ctx.refs[i].type + "," + ctx.refs[i].index] = true;
  try {
    for (var vi = 0; vi < ctx.seq.videoTracks.numTracks; vi++)
      if (!tracked["video," + vi] && ctx.seq.videoTracks[vi].clips.numItems)
        found.push("video " + vi + " (" + ctx.seq.videoTracks[vi].clips.numItems + ")");
    for (var ai = 0; ai < ctx.seq.audioTracks.numTracks; ai++)
      if (!tracked["audio," + ai] && ctx.seq.audioTracks[ai].clips.numItems)
        found.push("audio " + ai + " (" + ctx.seq.audioTracks[ai].clips.numItems + ")");
  } catch (e) {}
  return found.length ? "other tracks hold clips: " + found.join(", ") : null;
}

// Premiere's Extract acts on targeted tracks, so target the ones being cut and put the user's own
// targeting back afterwards. Also the cheapest candidate explanation for razor() doing nothing.
function targetTracks(ctx) {
  var saved = [];
  for (var i = 0; i < ctx.refs.length; i++) {
    var t = publicTrackOf(ctx, ctx.refs[i]), was = null;
    try { was = t.isTargeted(); } catch (e) {}
    try { t.setTargeted(true, true); } catch (e2) {}
    saved.push(was);
  }
  return saved;
}

function restoreTargeting(ctx, saved) {
  for (var i = 0; i < saved.length; i++) {
    if (saved[i] === null || saved[i] === undefined) continue;
    try { publicTrackOf(ctx, ctx.refs[i]).setTargeted(saved[i], true); } catch (e) {}
  }
}

function readSequenceInOut(ctx) {
  var inSec = null, outSec = null;
  try { inSec = anySeconds(ctx.qeSeq.inPoint); } catch (e) {}
  try { outSec = anySeconds(ctx.qeSeq.outPoint); } catch (e2) {}
  if (inSec === null) { try { inSec = anySeconds(ctx.seq.getInPoint()); } catch (e3) {} }
  if (outSec === null) { try { outSec = anySeconds(ctx.seq.getOutPoint()); } catch (e4) {} }
  return { inSec: inSec, outSec: outSec };
}

function describeInOut(io) {
  return "in " + (io.inSec === null ? "?" : io.inSec.toFixed(3) + "s") + ", out " + (io.outSec === null ? "?" : io.outSec.toFixed(3) + "s");
}

// Sets the sequence in/out to the frame grid around [a,b] and only reports success if they read
// back as those frames, to better than a third of a frame. The gate on calling extract() at all, so
// "it didn't throw" is explicitly not good enough — and the precision is not fussiness: the
// 2026-11-06 run set these in plain seconds, passed a ±0.05s check, and still left a one-frame hole
// at every cut, because a boundary named in seconds can land on the wrong side of a frame.
//
// So: the exact tick value of the frame is computed here, and the request is made in ticks first
// (lossless), then as seconds a quarter-frame INSIDE the frame (so flooring and rounding agree), and
// only then as the plain seconds that the earlier run used. Confirmed 2026-11-06 that every QE way
// here silently fails to take and only the public seq.setInPoint/setOutPoint moves them; the QE ways
// stay first for other Premiere versions, and cost nothing because each one is verified.
// `outBias` (in seconds) shifts the out point when the caller has learned that Premiere's out point
// includes the frame it sits on.
function setSequenceInOut(ctx, a, b, outBias) {
  var ft = frameTicks(ctx);
  var ticksA = snapTicks(ctx, a), ticksB = snapTicks(ctx, b + (outBias || 0));
  var wantA = ticksA / TICKS_PER_SECOND, wantB = ticksB / TICKS_PER_SECOND;
  var inside = ft / 4, insideA = (ticksA + inside) / TICKS_PER_SECOND, insideB = (ticksB + inside) / TICKS_PER_SECOND;
  var strA = String(ticksA), strB = String(ticksB), ways = [];
  ways.push(function () { ctx.qeSeq.setInOutPoints(strA, strB); });
  ways.push(function () { ctx.qeSeq.setInOutPoints(ticksA, ticksB); });
  ways.push(function () { ctx.qeSeq.setInPoint(strA); ctx.qeSeq.setOutPoint(strB); });
  ways.push(function () { ctx.seq.setInPoint(strA); ctx.seq.setOutPoint(strB); });
  // Exact frame boundary before the nudged value, always. A sub-frame in point is what leaves a
  // one-frame hole: Premiere trims the clip on frames but drops the rippled tail AT the in point
  // and snaps that up, so the join lands a frame late (confirmed 2026-11-07 — content out 0.434 s,
  // length in only 0.400 s, hole at the in point exactly one frame wide). The quarter-frame nudge
  // guards against a value that floors to the frame before; it is the lesser risk, so it goes last.
  ways.push(function () { ctx.seq.setInPoint(wantA); ctx.seq.setOutPoint(wantB); });
  ways.push(function () { ctx.qeSeq.setInOutPoints(wantA, wantB); });
  ways.push(function () { ctx.seq.setInPoint(insideA); ctx.seq.setOutPoint(insideB); });
  ways.push(function () { ctx.qeSeq.setInOutPoints(insideA, insideB); });
  var tol = ft ? 0.3 * ft / TICKS_PER_SECOND : 0.01, last = "";
  for (var i = 0; i < ways.length; i++) {
    try { ways[i](); } catch (e) { last = "way " + i + " threw: " + e; continue; }
    var got = readSequenceInOut(ctx);
    if (got.inSec !== null && got.outSec !== null && Math.abs(got.inSec - wantA) <= tol && Math.abs(got.outSec - wantB) <= tol) {
      trace("  in/out <- " + wantA.toFixed(3) + "–" + wantB.toFixed(3) + "s (ticks " + ticksA + "–" + ticksB +
            ") by way " + i + ", read back " + got.inSec.toFixed(3) + "–" + got.outSec.toFixed(3) + "s");
      return { ok: true, way: i };
    }
    last = "way " + i + " left them at " + describeInOut(got) + " (wanted " + wantA.toFixed(4) + "–" + wantB.toFixed(4) + "s)";
  }
  return { ok: false, why: last || "no way to set in/out points" };
}

// The in/out marks belong to the user, not to this edit, so they get cleared afterwards. Restoring
// whatever was read beforehand (what the 2026-11-06 version did) is worse than useless: with no
// marks set to begin with, "restoring" painted an in/out bar across the whole sequence.
function clearSequenceInOut(ctx) {
  var ways = [];
  if (typeof ctx.seq.clearInPoint === "function")
    ways.push(function () { ctx.seq.clearInPoint(); ctx.seq.clearOutPoint(); });
  if (typeof ctx.seq.clearInOutPoints === "function")
    ways.push(function () { ctx.seq.clearInOutPoints(); });
  ways.push(function () { ctx.qeSeq.setInOutPoints("0", "0"); });
  ways.push(function () { ctx.seq.setInPoint(0); ctx.seq.setOutPoint(0); });
  for (var i = 0; i < ways.length; i++) {
    try { ways[i](); return true; } catch (e) {}
  }
  return false;
}

// ------------------------------------------------------------- strategy 2: razor, lift, ripple
function razorStrategy(ctx) {
  var candidates = razorCandidates(ctx);
  if (!candidates.length) return { ok: false, why: "no candidate split/razor method exists on the QE track or the QE sequence" };
  var savedTargets = targetTracks(ctx);
  try {
    // Phase 1: split both edges of every cut and lift the piece out. Nothing shifts, so every
    // remaining cut time stays valid as we go.
    for (var ci = 0; ci < ctx.cuts.length; ci++) {
      for (var ti = 0; ti < ctx.refs.length; ti++) {
        var r = splitAndLift(ctx, ctx.refs[ti], ctx.cuts[ci][0], ctx.cuts[ci][1], candidates);
        if (!r.ok) return { ok: false, mutated: r.mutated || ci > 0 || ti > 0,
                            why: "cut " + (ci + 1) + "/" + ctx.cuts.length + " (" + ctx.cuts[ci][0].toFixed(3) + "–" +
                                 ctx.cuts[ci][1].toFixed(3) + "s) on " + refName(ctx.refs[ti]) + ": " + r.why };
      }
    }
    // Phase 2: ripple each gap closed, last one first so the earlier gaps stay where we left them.
    for (var cj = ctx.cuts.length - 1; cj >= 0; cj--) {
      for (var tj = 0; tj < ctx.refs.length; tj++) {
        var a = ctx.cuts[cj][0], b = ctx.cuts[cj][1];
        var gerr = closeGapAt(ctx, ctx.refs[tj], (a + b) / 2, b - a);
        if (gerr) return { ok: false, mutated: true,
                           why: "every piece was lifted out, but the gap from cut " + (cj + 1) + " on " + refName(ctx.refs[tj]) +
                                " could not be rippled closed: " + gerr + " — the dead air is gone but the holes are still there" };
      }
    }
    return { ok: true };
  } finally { restoreTargeting(ctx, savedTargets); }
}

// Candidate split methods, in priority order: the names community QE scripts use first, then
// anything reflection reveals that looks razor-like. Needed because a plausible exact-name match can
// exist and run without throwing while doing nothing — confirmed 2026-11-05 for qeTrack.razor.
function razorCandidates(ctx) {
  var qeTrack = qeTrackOf(ctx, ctx.refs[0]), qeSeq = ctx.qeSeq, out = [], seen = {};
  function add(scope, name) {
    var target = (scope === "track") ? qeTrack : qeSeq, key = scope + "." + name;
    if (seen[key] || !target || typeof target[name] !== "function") return;
    seen[key] = true;
    out.push({ scope: scope, name: name });
  }
  var common = ["razor", "split", "splitClip", "cut", "razorAt", "addCut", "insertCut", "divideAt"];
  for (var i = 0; i < common.length; i++) add("track", common[i]);
  for (var j = 0; j < common.length; j++) add("seq", common[j]);
  var pattern = /raz|split|divide|sever/i;
  var tNames = qeReflectMethodNames(qeTrack);
  for (var k = 0; k < tNames.length; k++) if (pattern.test(tNames[k])) add("track", tNames[k]);
  var sNames = qeReflectMethodNames(qeSeq);
  for (var m = 0; m < sNames.length; m++) if (pattern.test(sNames[m])) add("seq", sNames[m]);
  return out;
}

function attemptKey(attempt) { return attempt.cand.scope + "." + attempt.cand.name + "/" + (attempt.arg ? attempt.arg.kind : "noarg"); }

// Every candidate method against every spelling of the time, plus a no-argument call for the
// razor-at-the-playhead reading (the playhead is parked by timeArgs before any of these run).
function splitAttempts(ctx, candidates, atSeconds) {
  var built = timeArgs(ctx, atSeconds), list = [];
  for (var c = 0; c < candidates.length; c++) {
    var name = candidates[c].scope + "." + candidates[c].name;
    list.push({ cand: candidates[c], arg: null, label: name + "() with the playhead parked there" });
    for (var s = 0; s < built.args.length; s++)
      list.push({ cand: candidates[c], arg: built.args[s], label: name + "(" + built.args[s].label + ")" });
  }
  return { attempts: list, park: built.park };
}

// Tries each combination until the track provably gains an item WITH A BOUNDARY AT atSeconds.
// A rising numItems alone isn't evidence: a method that splits at the playhead, or at zero, raises
// the count too, and accepting that would mean cutting in the wrong place. Remembers the
// combination that worked so the remaining cuts go straight to it.
function trySplit(ctx, qeTrack, candidates, atSeconds) {
  var tol = 0.004, before = qeTrack.numItems;
  var built = splitAttempts(ctx, candidates, atSeconds), order = [], rest = [];
  for (var i = 0; i < built.attempts.length; i++)
    (attemptKey(built.attempts[i]) === SPLIT_WINNER ? order : rest).push(built.attempts[i]);
  for (var j = 0; j < rest.length; j++) order.push(rest[j]);

  for (var k = 0; k < order.length; k++) {
    var attempt = order[k], target = (attempt.cand.scope === "track") ? qeTrack : ctx.qeSeq;
    try {
      if (attempt.arg === null) target[attempt.cand.name]();
      else target[attempt.cand.name](attempt.arg.value);
    } catch (e) { continue; }
    if (qeTrack.numItems <= before) continue;
    if (!splitBoundaryAt(qeTrack, atSeconds, tol))
      return { ok: false, mutated: true, why: attempt.label + " added a track item but not at " + atSeconds.toFixed(3) +
               "s — it split somewhere else. QE items: " + qeItemsSummary(qeTrack) };
    SPLIT_WINNER = attemptKey(attempt);
    return { ok: true, how: attempt.label };
  }
  return { ok: false, why: "none of " + order.length + " method/argument combinations changed the track. " +
           describePark(built.park) + ". " + qeMethodDump(qeTrack, ctx.qeSeq) };
}

function splitBoundaryAt(qeTrack, atSeconds, tol) {
  for (var i = 0; i < qeTrack.numItems; i++) {
    var qi = qeTrack.getItemAt(i), s = qeSeconds(qi.start), e = qeSeconds(qi.end);
    if (s !== null && Math.abs(s - atSeconds) <= tol) return true;
    if (e !== null && Math.abs(e - atSeconds) <= tol) return true;
  }
  return false;
}

// Splits the track at a and at b (unless a boundary is already there) and lifts the piece now
// spanning exactly [a,b].
function splitAndLift(ctx, ref, a, b, candidates) {
  var qeTrack = qeTrackOf(ctx, ref), tol = 0.004; // well under half a frame; cut edges arrive frame-snapped
  var ia = qeIndexAt(qeTrack, a, tol);
  if (ia < 0) return { ok: false, why: "no track item covers " + a.toFixed(3) + "s (already cut, or outside the clip?) — QE items: " + qeItemsSummary(qeTrack) };
  var mutated = false;
  if (Math.abs(qeSeconds(qeTrack.getItemAt(ia).start) - a) > tol) {
    var sa = trySplit(ctx, qeTrack, candidates, a);
    if (!sa.ok) return { ok: false, mutated: sa.mutated, why: "splitting at " + a.toFixed(3) + "s: " + sa.why };
    mutated = true;
  }
  var ib = qeIndexAt(qeTrack, b - tol / 2, tol); // b is an end boundary, not a covered instant
  if (ib < 0) return { ok: false, mutated: mutated, why: "no track item covers " + b.toFixed(3) + "s after splitting at " + a.toFixed(3) + "s" };
  if (Math.abs(qeSeconds(qeTrack.getItemAt(ib).end) - b) > tol) {
    var sb = trySplit(ctx, qeTrack, candidates, b);
    if (!sb.ok) return { ok: false, mutated: mutated || sb.mutated, why: "splitting at " + b.toFixed(3) + "s: " + sb.why };
    mutated = true;
  }
  var im = qeIndexAt(qeTrack, (a + b) / 2, tol);
  if (im < 0) return { ok: false, mutated: mutated, why: "the piece between " + a.toFixed(3) + "s and " + b.toFixed(3) + "s is gone after splitting" };
  var piece = qeTrack.getItemAt(im), ps = qeSeconds(piece.start), pe = qeSeconds(piece.end);
  if (ps === null || pe === null || Math.abs(ps - a) > tol || Math.abs(pe - b) > tol)
    return { ok: false, mutated: mutated, why: "the splits landed on [" + secStr(ps) + ", " + secStr(pe) + "] instead of [" +
             a.toFixed(3) + "s, " + b.toFixed(3) + "s]" };
  var lift = liftAt(ctx, ref, (a + b) / 2);
  if (!lift.ok) return { ok: false, mutated: mutated || lift.mutated, why: lift.why };
  return { ok: true };
}

// Lifts (removes without rippling) whatever item covers `at`. Uses QE's TrackItem.remove(ripple, …)
// because its ripple flag is the part that matters here; the public DOM does also have
// TrackItem.remove (confirmed 2026-11-06, contrary to an earlier note here) but what it does about
// rippling is unknown. QE's arguments are community lore, not documentation, so every shape gets
// tried — QE track items also have a rippleDelete worth trying before guessing at remove(true, …) —
// and the result is
// verified two ways: the item has to be gone, AND whatever followed it must not have moved. A
// remove that rippled when asked not to would pull the rest of the timeline out of sync silently.
function liftAt(ctx, ref, at) {
  var qeTrack = qeTrackOf(ctx, ref), idx = qeIndexAt(qeTrack, at, 0.004);
  if (idx < 0) return { ok: false, why: "QE sees no item at " + at.toFixed(3) + "s on " + refName(ref) + " — QE items: " + qeItemsSummary(qeTrack) };
  var qi = qeTrack.getItemAt(idx);
  if (typeof qi.remove !== "function") return { ok: false, why: "a QE track item has no remove() on this install: " + methodDump(qi) };
  var followed = nextItemStart(publicTrackOf(ctx, ref), at), before = measureAll(ctx);
  var shapes = [[false, false], [false, true], [false], []], tried = [];
  for (var i = 0; i < shapes.length; i++) {
    var label = "remove(" + shapes[i].join(",") + ")";
    try {
      if (shapes[i].length === 2) qi.remove(shapes[i][0], shapes[i][1]);
      else if (shapes[i].length === 1) qi.remove(shapes[i][0]);
      else qi.remove();
    } catch (e) { tried.push(label + " threw: " + e); continue; }
    if (itemCovering(publicTrackOf(ctx, ref), at)) {
      // Something is still there. If the call changed the track anyway, `qi` no longer describes
      // what it did and trying the next shape on it could remove some other item — stop instead.
      if (measuresDiffer(before, measureAll(ctx)))
        return { ok: false, mutated: true, why: label + " changed the track but left an item covering " + at.toFixed(3) +
                 "s, so what it actually did is unknown — stopping rather than trying another remove() shape" };
      tried.push(label + " left the item in place");
      continue;
    }
    if (followed !== null) {
      var now = nextItemStart(publicTrackOf(ctx, ref), at);
      if (now === null || Math.abs(now - followed) > 0.002)
        return { ok: false, mutated: true, why: label + " removed the item but also moved what followed it (was at " +
                 followed.toFixed(3) + "s, now " + (now === null ? "gone" : now.toFixed(3) + "s") + ") — it rippled when asked not to" };
    }
    return { ok: true, how: label };
  }
  return { ok: false, why: "none of the QE remove() shapes lifted the item at " + at.toFixed(3) + "s (" + tried.join("; ") + ")" };
}

// Ripple-deletes the gap covering `at`, found by position rather than by sweeping the track for
// every Empty item: a track may well have gaps the user put there on purpose, and closing those
// would shift their timeline for no reason. A gap with nothing after it isn't closed at all —
// there's nothing to pull left, and it's just the empty tail of the track.
function closeGapAt(ctx, ref, at, expectedLen) {
  var track = publicTrackOf(ctx, ref);
  if (nextItemStart(track, at) === null) return null;
  var qeTrack = qeTrackOf(ctx, ref), idx = qeIndexAt(qeTrack, at, 0.004);
  if (idx < 0) return "QE sees no item at " + at.toFixed(3) + "s — QE items: " + qeItemsSummary(qeTrack);
  var gap = qeTrack.getItemAt(idx);
  if (gap.type && String(gap.type) !== "Empty") return "the item at " + at.toFixed(3) + "s is a " + gap.type + ", not the Empty gap expected there";
  if (typeof gap.remove !== "function") return "a QE track item has no remove(): " + methodDump(gap);
  var before = measureAll(ctx), shapes = [[true, true], [true, false], [true]], tried = [];
  for (var i = 0; i < shapes.length; i++) {
    var label = "remove(" + shapes[i].join(",") + ")";
    try {
      if (shapes[i].length === 2) gap.remove(shapes[i][0], shapes[i][1]);
      else gap.remove(shapes[i][0]);
    } catch (e) { tried.push(label + " threw: " + e); continue; }
    var verdict = shrinkVerdict(ctx, before, measureAll(ctx), expectedLen);
    if (verdict.verdict === "ok") return null;
    if (verdict.verdict === "wrong") return label + " changed the timeline the wrong way: " + verdict.detail;
    tried.push(label + " did nothing");
  }
  return "no ripple-remove shape closed the " + expectedLen.toFixed(3) + "s gap at " + at.toFixed(3) + "s (" + tried.join("; ") + ")";
}

// ------------------------------------------------- strategy 3: rebuild from trimmed sub-clips
// Splits nothing: lift the whole clip off the track, then re-place every kept span as its own
// trimmed instance of the same project item, butted against the previous one. That IS the cut
// result, with each piece still a trim of the original media and still re-editable in Premiere.
//
// Overwrite, never insert: insert ripples everything to its right, which would undo the compaction
// being built here and shift the other tracks out from under it.
function rebuildStrategy(ctx) {
  var plans = [], i;
  // Everything that can be checked without touching the timeline is checked first, so an install
  // that can't do this at all declines with the sequence intact instead of losing the clip and
  // failing to put it back.
  for (i = 0; i < ctx.refs.length; i++) {
    var plan = planRebuild(ctx, ctx.refs[i]);
    if (plan.error) return { ok: false, why: plan.error };
    plans.push(plan);
  }
  for (i = 0; i < plans.length; i++) {
    var track = publicTrackOf(ctx, plans[i].ref), qeTrack = qeTrackOf(ctx, plans[i].ref);
    if (typeof track.overwriteClip !== "function" && (!qeTrack || typeof qeTrack.overwrite !== "function"))
      return { ok: false, why: "nothing can place a clip on " + refName(plans[i].ref) + ": the public track has no overwriteClip() " +
               "and the QE track has no overwrite(). " + methodDump(track) };
    // Prove the source-trim half works BEFORE anything is removed: set the project item's in/out to
    // the first kept span and read it back. A set that doesn't stick would put the wrong footage in
    // the timeline, so it's a reason to decline, not to push on.
    var trial = setProjectItemInOut(plans[i].projectItem, plans[i].segments[0].srcIn, plans[i].segments[0].srcOut);
    trace("  source-range test on the project item behind " + refName(plans[i].ref) + ": " +
          (trial.ok ? "works (mediaType " + trial.mediaType + ")" : "FAILED — " + trial.why));
    if (!trial.ok) return { ok: false, why: "can't set a source range on the project item behind " + refName(plans[i].ref) + ": " + trial.why };
  }

  var warnings = [], strayBefore = otherTrackCounts(ctx);
  for (i = 0; i < plans.length; i++)
    trace("rebuild plan for " + refName(plans[i].ref) + ": " + plans[i].pieces.length + " piece(s) spanning " + plans[i].start.toFixed(3) + "–" +
          plans[i].end.toFixed(3) + "s, source " + plans[i].inPoint.toFixed(3) + "–" + plans[i].outPoint.toFixed(3) +
          "s, " + plans[i].segments.length + " span(s) to keep, " + fr(ctx, plans[i].removed) + " to remove");
  for (i = 0; i < plans.length; i++) {
    // Every piece comes off, not just one: on a sequence that has already been cut the material is
    // many pieces and leaving any behind would have the new placements overwrite it piecemeal.
    for (var pz = 0; pz < plans[i].pieces.length; pz++) {
      var pc0 = plans[i].pieces[pz];
      var lift = liftAt(ctx, plans[i].ref, (pc0.s + pc0.e) / 2);
      if (!lift.ok)
        return { ok: false, mutated: lift.mutated || i > 0 || pz > 0,
                 why: "lifting piece " + (pz + 1) + "/" + plans[i].pieces.length + " off " +
                      refName(plans[i].ref) + " failed: " + lift.why };
      if (pz === 0)
        trace("  lifted " + plans[i].pieces.length + " piece(s) off " + refName(plans[i].ref) + ": " + lift.how);
    }
  }

  // An A/V source placed on a video track normally brings its audio with it (that's what dragging
  // one in does), so the video track goes first and the others are only rebuilt if the pieces
  // didn't turn up there by themselves.
  var order = [], firstVideo = -1;
  for (i = 0; i < plans.length; i++) if (plans[i].ref.type === "video" && firstVideo < 0) firstVideo = i;
  if (firstVideo < 0) firstVideo = 0;
  order.push(firstVideo);
  for (i = 0; i < plans.length; i++) if (i !== firstVideo) order.push(i);

  var placedSeparately = 0, slack = 0, cursor = null, placedAt = [], prevAsk = null;
  for (var o = 0; o < order.length; o++) {
    var p = plans[order[o]];
    prevAsk = null;    // per track: the previous span of THIS track, not of the one before it
    if (o > 0) {
      var came = segmentsAlreadyThere(ctx, p, placedAt);
      trace("  " + refName(p.ref) + ": " + (came ? "the pieces came along with the video placement, leaving them linked"
                                                 : "nothing usable came along with the video placement, so this track " +
                                                   "is placed on its own (its pieces end up unlinked)"));
      if (came) continue;
      placedSeparately++;
    }
    // Each piece is butted against the real end of the one before it, so a piece Premiere rounds a
    // frame short cannot leave a hole or a seam that disagrees with the other track.
    //
    // This was tried once before, on 2026-11-07, and pulled picture and sound 0.2 s apart — because
    // back then each track was placed separately and followed its OWN rounding. It is safe now:
    // the audio comes along with the video placement (one operation, both tracks), and any track
    // that still has to be placed on its own is given the positions the primary actually landed
    // on, not the planned ones. The planned positions drift by a frame here and there; the content
    // of each piece is unchanged, and picture and sound stay locked, which is what matters.
    for (var s = 0; s < p.segments.length; s++) {
      var want = p.segments[s];
      if (o === 0) {
        if (cursor !== null && Math.abs(cursor - want.at) > 0.5 * ctx.frame)
          want = { at: cursor, len: want.len, srcIn: want.srcIn, srcOut: want.srcOut };
      } else if (placedAt[s] !== undefined && Math.abs(placedAt[s] - want.at) > 0.5 * ctx.frame) {
        want = { at: placedAt[s], len: want.len, srcIn: want.srcIn, srcOut: want.srcOut };
      }
      want.prevAsk = prevAsk;
      var pr = placeSegment(ctx, p, want);
      prevAsk = { at: pr.ok && pr.at !== undefined ? pr.at : want.at, len: want.len,
                  srcIn: want.srcIn, srcOut: want.srcOut, noRetry: true };
      if (pr.ok && (Math.abs(pr.posOff || 0) > 0.5 * ctx.frame || Math.abs(pr.slack || 0) > 0.5 * ctx.frame))
        trace("  MISSED " + refName(p.ref) + " span " + (s + 1) + "/" + p.segments.length + ": asked " +
              want.at.toFixed(3) + "s for " + want.len.toFixed(3) + "s, landed " + pr.at.toFixed(3) + "s–" +
              pr.end.toFixed(3) + "s (position " + fr(ctx, pr.posOff || 0) + ", length " + fr(ctx, pr.slack || 0) + ")");
      if (o === 0 && s === 0 && pr.ok) {
        var landedOn = [], q;
        for (q = 0; q < ctx.seq.audioTracks.numTracks; q++)
          if (itemCovering(publicTrackOf(ctx, { type: "audio", index: q }), want.at + want.len / 2))
            landedOn.push("audio " + q);
        trace("  after the first video placement, audio tracks holding something there: " +
              (landedOn.length ? landedOn.join(", ") : "none"));
      }
      if (s < 3 || s > p.segments.length - 3 || !pr.ok)
        trace("  " + refName(p.ref) + " span " + (s + 1) + "/" + p.segments.length + ": " +
              want.len.toFixed(3) + "s of source " + want.srcIn.toFixed(3) + "s -> timeline " +
              want.at.toFixed(3) + "s — " + (pr.ok ? pr.how : "FAILED: " + pr.why));
      if (pr.ok && Math.abs(pr.slack || 0) > 0.5 * ctx.frame) slack++;
      if (o === 0) {
        var landed = pr.ok ? itemCovering(publicTrackOf(ctx, p.ref), want.at + want.len / 2) : null;
        cursor = landed ? landed.end.seconds : want.at + want.len;
        placedAt[s] = landed ? landed.start.seconds : want.at;
      }
      if (!pr.ok) {
        var rolledBack = rollback(ctx, plans);
        for (var r = 0; r < plans.length; r++) restoreProjectItemInOut(plans[r]);
        return { ok: false, mutated: !!rolledBack,
                 why: "placing kept span " + (s + 1) + "/" + p.segments.length + " (" + p.segments[s].len.toFixed(3) +
                      "s at " + p.segments[s].at.toFixed(3) + "s) on " + refName(p.ref) + " failed: " + pr.why +
                      (rolledBack ? " — AND PUTTING THE CLIP BACK FAILED: " + rolledBack + ". Undo now."
                                  : " — the clip was put back, so the timeline is as it was") };
      }
    }
  }
  if (slack)
    warnings.push(slack + " piece(s) came out a frame longer or shorter than asked for and could not be trimmed " +
                  "to size — Premiere rounds a source range to frames on video and to samples on audio; the " +
                  "pieces are still in their planned places, so picture and sound stay together");
  if (placedSeparately && plans.length > 1)
    warnings.push("the video and audio pieces were placed separately, so they aren't linked to each other — dragging one in the timeline won't move the other");

  // Where does each track actually cut? A seam that lands a frame apart on picture and sound is a
  // J-cut nobody asked for, and it is invisible in the per-track numbers — both tracks can be
  // perfectly gapless and still disagree about where the joins are.
  if (plans.length > 1) {
    var vPlan = null, aPlan = null;
    for (i = 0; i < plans.length; i++) {
      if (plans[i].ref.type === "video" && !vPlan) vPlan = plans[i];
      if (plans[i].ref.type === "audio" && !aPlan) aPlan = plans[i];
    }
    if (vPlan && aPlan) {
      var vEdges = itemEdges(ctx, vPlan.ref), aEdges = itemEdges(ctx, aPlan.ref), off = [], half = 0.5 * ctx.frame;
      for (var vi = 0; vi < vEdges.length; vi++) {
        var nearest = null;
        for (var ai = 0; ai < aEdges.length; ai++)
          if (nearest === null || Math.abs(aEdges[ai] - vEdges[vi]) < Math.abs(nearest - vEdges[vi])) nearest = aEdges[ai];
        if (nearest !== null && Math.abs(nearest - vEdges[vi]) > half)
          off.push({ at: vEdges[vi], by: nearest - vEdges[vi] });
      }
      if (off.length) {
        var worst = 0, parts = [];
        for (var o2 = 0; o2 < off.length; o2++) {
          if (Math.abs(off[o2].by) > Math.abs(worst)) worst = off[o2].by;
          if (o2 < 3) parts.push(fr(ctx, off[o2].by) + " at " + off[o2].at.toFixed(2) + "s");
        }
        trace("  seams where picture and sound cut at different times: " + off.length + " (" + parts.join(", ") + ")");
        warnings.push(off.length + " seam(s) cut at different times on picture and sound, worst " + fr(ctx, worst) +
                      " (" + parts.join(", ") + ") — that is the J-cut look");
      } else {
        trace("  every seam cuts at the same time on picture and sound");
      }
    }
  }

  // Report any dead space the rebuild left between the spans it placed. Spans are placed at
  // computed frame-exact positions, so consecutive ones should abut exactly; a hole means a clip
  // came out a different length than its source range asked for, and the user should know where.
  var gapsReported = {};   // tracks this strategy has already warned about, so the ladder doesn't repeat it
  for (i = 0; i < plans.length; i++) {
    var lastSeg = plans[i].segments[plans[i].segments.length - 1];
    var rebuiltEnd = lastSeg.at + lastSeg.len, holes = gapsOn(ctx, plans[i].ref), inside = [];
    for (var g2 = 0; g2 < holes.length; g2++)
      if (holes[g2].at >= plans[i].start - 0.001 && holes[g2].at < rebuiltEnd - 0.001) inside.push(holes[g2]);
    if (inside.length) {
      trace("  " + refName(plans[i].ref) + " has " + describeGaps(inside, ctx.frame) + " between the spans");
      gapsReported[refName(plans[i].ref)] = true;
      // A hole means a placed piece came out SHORTER than asked for — not a frame-grid problem
      // (the cut times are exact frame multiples; verified 2026-11-08 straight out of plan_cuts).
      // One request places picture and sound together, and Premiere rounds video to frames and
      // audio to samples, so the audio of a piece can end a frame before the next one starts.
      // Which track it is on decides how much it matters: a video hole is a visible black frame,
      // an audio hole is a frame of silence at a seam whose edges are already at the noise floor.
      warnings.push(refName(plans[i].ref) + " has " + describeGaps(inside, ctx.frame) +
                    " of dead space between the pieces — a placed piece came out shorter than asked for" +
                    (isAudioRef(plans[i].ref) ? " (audio rounds to samples, not frames; at a seam this quiet it is inaudible)" : ""));
    }
  }

  for (i = 0; i < plans.length; i++) {
    if (plans[i].removed <= ctx.frame) continue;
    var gerr = closeGapAt(ctx, plans[i].ref, plans[i].end - plans[i].removed / 2, plans[i].removed);
    if (gerr) warnings.push("the " + plans[i].removed.toFixed(2) + "s gap left at " + (plans[i].end - plans[i].removed).toFixed(2) +
                            "s on " + refName(plans[i].ref) + " could not be rippled closed (" + gerr + ") — close it by hand, and until you do, " +
                            "anything after it is out of sync with the tracks where it did close");
  }
  var strayNow = otherTrackCounts(ctx);
  for (var k in strayBefore)
    if (strayNow[k] > strayBefore[k])
      warnings.push("placing the clip also put " + (strayNow[k] - strayBefore[k]) + " new item(s) on " + k.replace(",", " track ") +
                    ", which wasn't part of the plan — check it and delete them (or undo everything)");
  for (i = 0; i < plans.length; i++) restoreProjectItemInOut(plans[i]);
  return { ok: true, warnings: warnings, gapsReported: gapsReported };
}




// Puts a lifted clip back exactly as it was: its own full source range at its own position, using
// the same placement that does the real work. This is the safety net instead of a rehearsal — there
// is nowhere safe to rehearse inside a full sequence (past the end, Premiere clamps the placement
// back into the content; on an empty video track, an A/V source still drops its audio onto an audio
// track that has the user's audio on it — which is how a test placement came to delete A1,
// 2026-11-07). So the first real placement is the test, and this undoes the lift if it fails.
function restoreOriginal(ctx, plan) {
  // Put every piece back exactly where it was, each with its own source range. Placing them in
  // order means a piece can only ever overwrite what a later one will replace anyway.
  for (var i = 0; i < plan.pieces.length; i++) {
    var pc = plan.pieces[i];
    var set = setProjectItemInOut(plan.projectItem, pc.pin, pc.pout);
    if (!set.ok) return "could not set piece " + (i + 1) + "'s source range back (" + set.why + ")";
    var pr = placeSegment(ctx, plan, { at: pc.s, len: pc.e - pc.s, srcIn: pc.pin, srcOut: pc.pout }, plan.ref);
    if (!pr.ok) return "piece " + (i + 1) + "/" + plan.pieces.length + ": " + pr.why;
  }
  return null;
}

// Rolls every lifted clip back. Placing the whole clip over whatever spans were already put down
// overwrites them, so this works at any point in the run, not just before the first placement.
function rollback(ctx, plans) {
  var failed = [];
  for (var i = 0; i < plans.length; i++) {
    var why = restoreOriginal(ctx, plans[i]);
    trace("  rollback of " + refName(plans[i].ref) + ": " + (why ? "FAILED — " + why : "clip restored"));
    if (why) failed.push(refName(plans[i].ref) + " (" + why + ")");
  }
  return failed.length ? failed.join("; ") : null;
}

// What to put back on one track: the clip being cut, the kept spans in both timeline and source
// time, and enough of its original shape to verify the edit afterwards.
function planRebuild(ctx, ref) {
  var track = publicTrackOf(ctx, ref), ci;
  // EVERY item on the track, ascending — not one clip. After a previous cut (the pause/filler tool,
  // say) the same source sits on the timeline as many trimmed pieces, and a tool run afterwards has
  // to treat all of them as one body of material. One clip is simply N = 1. Reported 2026-11-08:
  // "after cutting the sequence with the removal tool, the retake and stutter tool isn't functional
  // anymore" — the old version planned from the single item covering the first cut.
  var pieces = [], projectItem = null, ident = null;
  for (ci = 0; ci < track.clips.numItems; ci++) {
    var it = track.clips[ci];
    var ps = it.start.seconds, pe = it.end.seconds, pin = it.inPoint.seconds, pout = it.outPoint.seconds;
    if (pe - ps <= ctx.frame / 4) continue;                       // slivers are not material
    // Source and timeline have to run at the same rate or a cut time means nothing as a source
    // range: a speed change or a still would silently put every cut in the wrong place.
    if (Math.abs((pout - pin) - (pe - ps)) > 2 * ctx.frame)
      return { error: "a piece on " + refName(ref) + " plays " + (pout - pin).toFixed(3) + "s of source across " +
                      (pe - ps).toFixed(3) + "s of timeline (a speed change, or a still) — rebuilding it from " +
                      "source ranges would put the cuts in the wrong place" };
    if (!it.projectItem) return { error: "a clip on " + refName(ref) + " has no projectItem to re-place it from" };
    // Every piece must come from the SAME source, or one project item's in/out can't describe them.
    var id = null;
    try { id = String(it.projectItem.nodeId); } catch (eId) { try { id = String(it.projectItem.name); } catch (eN) { id = null; } }
    if (ident === null) { ident = id; projectItem = it.projectItem; }
    else if (id !== null && id !== ident)
      return { error: refName(ref) + " holds pieces of more than one source, so this can't rebuild it from a " +
                      "single project item — cut the clips separately" };
    pieces.push({ s: ps, e: pe, pin: pin, pout: pout });
  }
  if (!pieces.length) return { error: "no clips on " + refName(ref) + " to rebuild" };
  var s0 = pieces[0].s, e0 = pieces[pieces.length - 1].e;
  for (var c = 0; c < ctx.cuts.length; c++)
    if (ctx.cuts[c][0] < s0 - 0.001 || ctx.cuts[c][1] > e0 + 0.001)
      return { error: "cut " + (c + 1) + " (" + ctx.cuts[c][0].toFixed(3) + "–" + ctx.cuts[c][1].toFixed(3) +
                      "s) falls outside the material on " + refName(ref) + " (" + s0.toFixed(3) + "–" + e0.toFixed(3) + "s)" };

  // Kept spans, piece by piece. A span never crosses a piece boundary, because each piece has its
  // own source range. `at` advances only by what is kept, which compacts the result — and closes
  // any gap left between the existing pieces as a side effect.
  var segments = [], at = s0, k, pc;
  for (var g = 0; g < pieces.length; g++) {
    pc = pieces[g];
    var cursor = pc.s;
    for (k = 0; k < ctx.cuts.length; k++) {
      var a = Math.max(ctx.cuts[k][0], pc.s), b = Math.min(ctx.cuts[k][1], pc.e);
      if (b <= a) continue;                                        // this cut isn't in this piece
      if (a - cursor > ctx.frame / 2) {
        segments.push({ at: at, len: a - cursor, srcIn: cursor - pc.s + pc.pin, srcOut: a - pc.s + pc.pin });
        at += a - cursor;
      }
      if (b > cursor) cursor = b;
    }
    if (pc.e - cursor > ctx.frame / 2) {
      segments.push({ at: at, len: pc.e - cursor, srcIn: cursor - pc.s + pc.pin, srcOut: pc.e - pc.s + pc.pin });
      at += pc.e - cursor;
    }
  }
  if (!segments.length) return { error: "the cuts would remove everything on " + refName(ref) + ", leaving nothing behind" };

  var kept = 0;
  for (var q = 0; q < segments.length; q++) kept += segments[q].len;
  return { ref: ref, projectItem: projectItem, pieces: pieces, start: s0, end: e0,
           inPoint: pieces[0].pin, outPoint: pieces[pieces.length - 1].pout,
           segments: segments, removed: (e0 - s0) - kept, saved: readProjectItemInOut(projectItem, null) };
}

// Did the pieces turn up on this track by themselves, correctly? Anything less than every span in
// the right place with the right source in-point is treated as "no" and placed properly below —
// overwrite replaces whatever is there, so a partial or wrong auto-placement is not a problem to
// work around, just something not to rely on.
// `placedAt` is where the primary track's pieces ACTUALLY ended up, which is what this has to
// compare against — not the plan. Retries and butting move pieces by a frame at a time and the
// shifts accumulate (24 frames by the end of one talk), so checking the planned positions declared
// the audio missing when it was sitting right there, and it got placed a second time: unlinked,
// and free to round differently. Confirmed 2026-11-08 by the 54 offset seams that followed.
function segmentsAlreadyThere(ctx, plan, placedAt) {
  var track = publicTrackOf(ctx, plan.ref), tol = Math.max(0.02, 1.5 * ctx.frame);
  for (var i = 0; i < plan.segments.length; i++) {
    var seg = plan.segments[i];
    var at = (placedAt && placedAt[i] !== undefined) ? placedAt[i] : seg.at;
    seg = { at: at, len: seg.len, srcIn: seg.srcIn, srcOut: seg.srcOut };
    var it = itemCovering(track, seg.at + seg.len / 2);
    if (!it) return false;
    // checkPlacement returns an OBJECT, and every object is truthy — testing it directly said "not
    // there" even when the pieces were perfect, so the audio Premiere had just placed alongside the
    // video got placed a second time, leaving the two unlinked and free to round differently
    // (confirmed 2026-11-08: the trace said audio arrived, the check said it hadn't).
    var v = checkPlacement(it, seg, tol, ctx.frame);
    if (v.fatal || Math.abs(v.slack || 0) > tol) return false;
  }
  return true;
}

function placeSegment(ctx, plan, seg, refOverride) {
  var ref = refOverride || plan.ref;
  var tol = Math.max(0.02, 1.5 * ctx.frame);
  // Ask for exactly the range wanted. Insetting the out point by a quarter frame was tried
  // 2026-11-08 and made it worse — every video piece came out a frame short, the picture started a
  // frame late at 0, and the offset seams went from 46 to 182. Premiere is not rounding the way
  // that assumed, and the seams are handled by where the next piece is placed instead.
  var set = setProjectItemInOut(plan.projectItem, seg.srcIn, seg.srcOut);
  if (!set.ok) return { ok: false, why: "couldn't set the source range on the project item: " + set.why };
  var attempts = placeAttempts(ctx, ref, plan.projectItem, seg.at), tried = [], before = measureAll(ctx);
  for (var i = 0; i < attempts.length; i++) {
    try { attempts[i].run(); } catch (e) { tried.push(attempts[i].label + " threw: " + e); continue; }
    var placed = itemCovering(publicTrackOf(ctx, ref), seg.at + seg.len / 2);
    if (!placed) {
      // Nothing where it was asked for, but the call did something somewhere: trying the next shape
      // would just scatter more clips around the timeline.
      if (measuresDiffer(before, measureAll(ctx)))
        return { ok: false, mutated: true, why: attempts[i].label + " changed the track without putting anything at " +
                 seg.at.toFixed(3) + "s — stopping rather than trying another way to place it" };
      tried.push(attempts[i].label + " placed nothing there");
      continue;
    }
    var v = checkPlacement(placed, seg, tol, ctx.frame);
    if (v.fatal || Math.abs(v.slack || 0) > 0.5 * ctx.frame) {
      // A public TrackItem's end is writable, so pull the right edge to exactly where it belongs.
      trimEnd(placed, seg.at + seg.len);
      placed = itemCovering(publicTrackOf(ctx, ref), seg.at + seg.len / 2);
      v = placed ? checkPlacement(placed, seg, tol, ctx.frame) : { fatal: "the item vanished while being trimmed" };
    }
    if (v.fatal) return { ok: false, mutated: true, why: attempts[i].label + " placed an item but " + v.fatal +
                          " — the piece now in the timeline is NOT the footage that was planned" };
    PLACE_WINNER = attempts[i].kind;

    // Premiere sometimes starts a clip one frame later than asked while ending it exactly where
    // asked, and sometimes returns it a frame short — measured 2026-11-08, on 24 of 177 spans.
    // Nothing in the request marks those spans out and four attempts at modelling the rounding
    // were all wrong, so this does not model it: ask again with the position and the source range
    // each corrected by exactly what the last attempt got wrong, and keep the best landing.
    //
    // It has to be a loop, not two one-shot fixes. The two corrections interact — asking for more
    // source changed whether the placement landed late, so correcting both at once overshot the
    // position by a frame on four spans. Three attempts is plenty; it converges in one or two.
    if (!seg.noRetry) {
      var best = v, bestAsk = null, askAt = seg.at, askOut = seg.srcOut, lastAsk = null, earliest = v.at;
      for (var tryN = 0; tryN < 3; tryN++) {
        var posErr = best.at - seg.at, lenErr = best.slack || 0;
        if (Math.abs(posErr) <= 0.5 * ctx.frame && Math.abs(lenErr) <= 0.5 * ctx.frame) break;
        askAt -= posErr;
        // There is nothing before the start of the sequence to ask for. A piece that lands late at
        // position 0 used to send this loop to a negative timecode, which fails — and the failure
        // broke out BEFORE the trace line below, so it looked like no retry had been attempted at
        // all (2026-11-08: one black frame at 0.000s on the real sequence, silently). Clamp instead
        // and let the source-range correction do the work: the piece is a frame short and anchored
        // at its end, so asking for a frame more source is the correction that can still help.
        if (askAt < 0) {
          if (tryN === 0)
            trace("    span at " + seg.at.toFixed(3) + "s landed " + fr(ctx, posErr) +
                  " late but there is no earlier position to ask for — correcting the source range only");
          askAt = 0;
        }
        askOut -= lenErr;
        if (askOut > plan.outPoint) askOut = plan.outPoint;
        // A clamped ask can come out identical to the one just tried (position 0, where the
        // correction has nowhere to go). Premiere is deterministic, so re-asking is guaranteed to
        // give the same answer — it burned three attempts at 0.000s on 2026-11-08 before this.
        if (lastAsk && Math.abs(askAt - lastAsk.at) < 0.1 * ctx.frame &&
                       Math.abs(askOut - lastAsk.srcOut) < 0.1 * ctx.frame) {
          trace("    span at " + seg.at.toFixed(3) + "s: the corrected ask is identical to the last one — " +
                "Premiere is deterministic, so not asking again");
          break;
        }
        lastAsk = { at: askAt, len: seg.len, srcIn: seg.srcIn, srcOut: askOut, noRetry: true };
        var attempt = placeSegment(ctx, plan, lastAsk, ref);
        // Never break out quietly: a retry that cannot be placed is exactly what needs to show up
        // in the trace, since the piece then keeps whatever it got on the first attempt.
        if (!attempt.ok) {
          trace("    retry " + (tryN + 1) + " for the span at " + seg.at.toFixed(3) +
                "s could not be placed: " + attempt.why);
          break;
        }
        if (attempt.at < earliest) earliest = attempt.at;
        trace("    retry " + (tryN + 1) + " for the span at " + seg.at.toFixed(3) + "s: asked " +
              askAt.toFixed(3) + "s -> landed " + attempt.at.toFixed(3) + "s (position " +
              fr(ctx, attempt.at - seg.at) + ", length " + fr(ctx, attempt.slack || 0) + ")");
        if (Math.abs(attempt.at - seg.at) + Math.abs(attempt.slack || 0) <
            Math.abs(best.at - seg.at) + Math.abs(best.slack || 0)) {
          best = attempt;
          bestAsk = lastAsk;
        }
      }
      // The timeline holds whatever was placed LAST, which is not necessarily the best — put the
      // best one back if the final attempt wasn't it.
      if (bestAsk && lastAsk !== bestAsk) {
        var redo = placeSegment(ctx, plan, bestAsk, ref);
        if (redo.ok) best = redo;
      }
      v = best;
      // Last resort at the HEAD of the timeline. Premiere deterministically refuses to begin this
      // piece on frame 0 (three identical asks, 2026-11-08), and position 0 is the one place the
      // closed loop cannot correct by asking earlier — leaving a black frame at 0.000s, which is
      // far more visible than a mid-timeline seam. A public TrackItem's `end` is writable (trimEnd),
      // so its `start` plausibly is too: pulling the left edge extends the piece into the source
      // material before its in-point, which here is the lead silence being discarded anyway.
      // Accepted ONLY if the position error actually improves and the piece still holds the footage
      // it should; otherwise the earlier landing stands.
      if (Math.abs(v.at - seg.at) > 0.5 * ctx.frame && seg.at <= 0.5 * ctx.frame && seg.srcIn > ctx.frame) {
        var head = itemCovering(publicTrackOf(ctx, ref), seg.at + seg.len / 2);
        if (head) {
          var wasAt = v.at;
          trimStart(head, seg.at);
          var after = itemCovering(publicTrackOf(ctx, ref), seg.at + seg.len / 2);
          var w = after ? checkPlacement(after, { at: seg.at, len: seg.len + (wasAt - seg.at),
                                                  srcIn: seg.srcIn - (wasAt - seg.at) }, tol, ctx.frame)
                        : { fatal: "the piece vanished while its left edge was being pulled" };
          // checkPlacement's tolerance is 1.5 frames, which would wave through a MOVE (start 0,
          // same source in-point, content shifted a frame) — that is a frame of A/V desync, not a
          // filled hole. So prove the in-point moved earlier by the amount the left edge did.
          var grew = false;
          try {
            grew = after && Math.abs(after.inPoint.seconds - (seg.srcIn - (wasAt - seg.at))) <= 0.5 * ctx.frame;
          } catch (eIn) { grew = false; }
          if (!w.fatal && grew && Math.abs(w.at - seg.at) < Math.abs(wasAt - seg.at)) {
            trace("    span at " + seg.at.toFixed(3) + "s: pulled its left edge from " + wasAt.toFixed(3) +
                  "s to " + w.at.toFixed(3) + "s (one frame of discarded lead fills the hole)");
            v = w;
          } else {
            trace("    span at " + seg.at.toFixed(3) + "s: pulling the left edge did not help (" +
                  (w.fatal || (grew ? "landed " + w.at.toFixed(3) + "s"
                                    : "it MOVED the piece instead of extending it, which would shift the " +
                                      "picture a frame against the sound")) + ") — leaving it at " +
                  wasAt.toFixed(3) + "s");
            if (!w.fatal && !grew) {   // put the edge back where it was
              trimStart(head, wasAt);
            }
          }
        }
      }
      var aligned = alignAudioEnd(ctx, plan, seg, ref, v);
      if (aligned) v = aligned;
      // A retry that lands a frame early trims the PREVIOUS piece back a frame, and the corrected
      // placement that follows does not put it back: overwrite only ever shortens what it lands
      // on. The video is re-placed and comes out right, but the previous piece's AUDIO keeps the
      // early end — which is the seam cutting a frame before the picture (measured 2026-11-08: 22
      // such edges, all on spans whose retry had gone early). So whenever a span needed retrying,
      // the one before it is laid down again with the parameters that worked for it, restoring its
      // tail right up to this span's start.
      // RE-LAY IS OFF. It trades one defect for a worse one. Measured across four configurations
      // on the same 26-minute sequence (2026-11-08):
      //
      //   no re-lay ................ 22 offset seams,  0 holes   <- this is what ships
      //   broad, unverified ........ 11 offset seams,  7 holes
      //   only after landing early . 28 offset seams,  2 holes
      //   broad, both ends verified .. 9 offset seams,  9 holes
      //
      // Every version that drove the offsets down pushed holes up: re-placing the previous span
      // restores its tail but gives Premiere another chance to land a frame off, and no amount of
      // verifying fixed that. A hole is a MISSING FRAME — black, and visible. A one-frame offset
      // is a J-cut, which editors add on purpose. So the defect to keep is the offset.
      if (false && seg.prevAsk && tryN > 0) {
        var why = relayPrevious(ctx, plan, seg.prevAsk, v.at, ref, ctx);
        trace("    re-laid the previous span to end at " + v.at.toFixed(3) + "s: " + (why ? "FAILED — " + why : "ok"));
      }
    }
    return { ok: true, how: attempts[i].label, slack: v.slack || 0, posOff: v.at - seg.at,
             at: v.at, end: v.end };
  }
  return { ok: false, why: "nothing could place a clip at " + seg.at.toFixed(3) + "s (" + tried.join("; ") + ")" };
}

// Public DOM first (Track.overwriteClip is documented; whether it wants seconds, a ticks string or
// a Time differs between versions, hence the shapes), then QE's overwrite(), whose signature is
// unknown. QE's insert() exists too but is deliberately not used: it ripples.
// Argument shapes for placing a clip, in the order the evidence supports. A TICKS STRING placed a
// trimmed clip at exactly the right position (2026-11-07, verified for position, duration AND
// source in-point); the timecode form placed something somewhere else and cost a run, so it goes
// last and is only built when it might actually be used — building one parks the playhead.
// Whichever shape works is remembered for the rest of the job.
var PLACE_WINNER = null;

// Set once a run if per-mediaType source ranges turn out not to work, so the attempt isn't repeated
// at every seam. See alignAudioEnd.
var SPLIT_RANGE_DEAD = false;

function placementShapes(ctx, atSeconds) {
  var ticks = snapTicks(ctx, atSeconds), out = [], i;
  out.push({ kind: "ticks-string", label: "ticks \"" + ticks + "\"", value: String(ticks) });
  out.push({ kind: "ticks", label: "ticks " + ticks, value: ticks });
  out.push({ kind: "seconds", label: "seconds " + atSeconds.toFixed(3), value: atSeconds });
  var t = makeTime(atSeconds);
  if (t) out.push({ kind: "Time", label: "a Time object", value: t });
  if (ctx.fps) {
    var f = Math.round(atSeconds * ctx.fps);
    out.push({ kind: "frames", label: "frames " + f, value: f });
  }
  if (!PLACE_WINNER || PLACE_WINNER === "timecode") {
    var tc = timecodeFor(ctx, atSeconds);
    out.push({ kind: "timecode", label: "timecode \"" + tc.tc + "\"", value: tc.tc });
  }
  if (PLACE_WINNER)
    for (i = 0; i < out.length; i++)
      if (out[i].kind === PLACE_WINNER) { out.unshift(out.splice(i, 1)[0]); break; }
  return out;
}

function placeAttempts(ctx, ref, projectItem, atSeconds) {
  var list = [], track = publicTrackOf(ctx, ref), qeTrack = qeTrackOf(ctx, ref);
  var shapes = placementShapes(ctx, atSeconds), i, call;
  if (track && typeof track.overwriteClip === "function")
    for (i = 0; i < shapes.length; i++) {
      call = makeCall("Track.overwriteClip(projectItem, " + shapes[i].label + ")", track, "overwriteClip",
                      projectItem, shapes[i].value);
      call.kind = shapes[i].kind;
      list.push(call);
    }
  if (qeTrack && typeof qeTrack.overwrite === "function")
    for (i = 0; i < shapes.length; i++) {
      call = makeCall("QE track.overwrite(projectItem, " + shapes[i].label + ")", qeTrack, "overwrite",
                      projectItem, shapes[i].value);
      call.kind = shapes[i].kind;
      list.push(call);
    }
  return list;
}

// Wrong place or wrong footage is fatal. A duration a frame out is not: Premiere rounds a source
// range to whole frames on video and to samples on audio, so the same range can come back a frame
// longer on one track than on the other. That frame gets a trim attempt and is then reported rather
// than chased, because chasing it is what pulled picture and sound apart.
// Every edit point on a track: where each piece starts and ends, in order.
function itemEdges(ctx, ref) {
  var track = publicTrackOf(ctx, ref), out = [];
  try {
    for (var i = 0; i < track.clips.numItems; i++) {
      out.push(track.clips[i].start.seconds);
      out.push(track.clips[i].end.seconds);
    }
  } catch (e) {}
  out.sort(function (a, b) { return a - b; });
  return out;
}

// Lays a span down again so that it ENDS exactly where the next one starts — restoring a tail that
// an early retry trimmed. Both ends are checked, not just the end: verifying only the end left the
// re-laid piece free to land a frame late, which opened a hole in front of it (7 of them,
// 2026-11-08). Same closed loop as the main placement: correct by what was measured, keep the best,
// and put the best back if the last attempt wasn't it.
function relayPrevious(ctx, plan, ask, mustEndAt, ref) {
  var startAt = ask.at, best = null, bestAsk = null, lastAsk = null, cur = ask;
  for (var k = 0; k < 3; k++) {
    var r = placeSegment(ctx, plan, cur, ref);
    lastAsk = cur;
    if (!r.ok) return r.why;
    var startErr = r.at - startAt, endErr = r.end - mustEndAt;
    if (best === null || Math.abs(startErr) + Math.abs(endErr) < best.score) {
      best = { score: Math.abs(startErr) + Math.abs(endErr), startErr: startErr, endErr: endErr };
      bestAsk = cur;
    }
    if (Math.abs(startErr) <= 0.5 * ctx.frame && Math.abs(endErr) <= 0.5 * ctx.frame) return null;
    cur = { at: cur.at - startErr, len: mustEndAt - startAt, srcIn: cur.srcIn,
            srcOut: cur.srcOut - (endErr - startErr), noRetry: true };
  }
  if (bestAsk && lastAsk !== bestAsk) placeSegment(ctx, plan, bestAsk, ref);
  return "best it managed was " + fr(ctx, best.startErr) + " at the start, " + fr(ctx, best.endErr) + " at the end";
}

// Sets the source range for ONE media type and reports whether it read back. Unlike
// setProjectItemInOut, which hunts for any mediaType that works (4 on this install), this pins a
// specific one so video and audio can be given DIFFERENT ranges.
function setRangeFor(projectItem, srcIn, srcOut, mt) {
  try { projectItem.setOutPoint(srcOut, mt); projectItem.setInPoint(srcIn, mt); }
  catch (e) { return false; }
  var got = readProjectItemInOut(projectItem, mt);
  return got.inSec !== null && got.outSec !== null &&
         Math.abs(got.inSec - srcIn) < 0.02 && Math.abs(got.outSec - srcOut) < 0.02;
}

// The audio item that came along with a video placement, if any.
function linkedAudioAt(ctx, atSeconds) {
  for (var i = 0; i < ctx.seq.audioTracks.numTracks; i++) {
    var item = itemCovering(publicTrackOf(ctx, { type: "audio", index: i }), atSeconds);
    if (item) return item;
  }
  return null;
}

// One placement produces a video item and an audio item, and they can END a frame apart: video
// lands on frame boundaries, audio is sample-accurate. The next placement then trims them at
// different times, which is the J-cut — 11 joins out of 177, measured 2026-11-08.
//
// There is one lever left for this: ProjectItem's in/out can be set per mediaType, so the audio
// can be given a range a frame different from the video's. Nudge it by exactly the measured
// difference, place again, and keep it only if the two ends come out closer. If mediaType 1 and 2
// don't take on this build, nothing changes and the offset stays — no worse than before.
function alignAudioEnd(ctx, plan, seg, ref, v) {
  if (ref.type !== "video") return null;
  var mid = v.at + seg.len / 2, audio = linkedAudioAt(ctx, mid);
  if (!audio) return null;
  var diff = audio.end.seconds - v.end;
  if (Math.abs(diff) <= 0.5 * ctx.frame) return null;

  if (SPLIT_RANGE_DEAD) return null;
  if (!setRangeFor(plan.projectItem, seg.srcIn, seg.srcOut, 1) ||
      !setRangeFor(plan.projectItem, seg.srcIn, seg.srcOut - diff, 2)) {
    // Confirmed on this install 2026-11-08: only mediaType 4 (both at once) takes, so audio and
    // video cannot be given different ranges and their ends cannot be made to agree this way.
    // Said once, then stop trying — it costs two calls per seam and floods the trace.
    if (!SPLIT_RANGE_DEAD)
      trace("    audio/video ends differ by " + fr(ctx, diff) + " but mediaType 1/2 ranges won't set " +
            "on this install (only 4, which sets both together) — not retried for later seams");
    SPLIT_RANGE_DEAD = true;
    return null;
  }
  var again = placeSegment(ctx, plan, { at: seg.at, len: seg.len, srcIn: seg.srcIn,
                                        srcOut: seg.srcOut, noRetry: true }, ref);
  if (!again.ok) return null;
  var after = linkedAudioAt(ctx, again.at + seg.len / 2);
  var now = after ? after.end.seconds - again.end : diff;
  trace("    audio ended " + fr(ctx, diff) + " from the video; nudged its range -> " + fr(ctx, now));
  if (Math.abs(now) < Math.abs(diff)) return again;
  // no better: put the shared range back and place it as it was
  setProjectItemInOut(plan.projectItem, seg.srcIn, seg.srcOut);
  var back = placeSegment(ctx, plan, { at: seg.at, len: seg.len, srcIn: seg.srcIn,
                                       srcOut: seg.srcOut, noRetry: true }, ref);
  return back.ok ? back : null;
}

function checkPlacement(placed, seg, tol, frame) {
  var s, e, pin;
  try { s = placed.start.seconds; e = placed.end.seconds; pin = placed.inPoint.seconds; }
  catch (err) { return { fatal: "its times can't be read back (" + err + ")" }; }
  var posOff = s - seg.at;
  if (Math.abs(posOff) > tol)
    return { fatal: "it starts at " + s.toFixed(3) + "s instead of " + seg.at.toFixed(3) + "s" };
  if (Math.abs(pin - seg.srcIn) > tol)
    return { fatal: "it starts " + pin.toFixed(3) + "s into the source instead of " + seg.srcIn.toFixed(3) +
                    "s (the project item's in-point didn't take)" };
  // A frame either way is reported, not fatal: the next piece is butted against where this one
  // actually ended, so the seam stays clean regardless.
  var off = (e - s) - seg.len;
  if (Math.abs(off) > Math.max(2 * frame, tol))
    return { fatal: "it is " + (e - s).toFixed(3) + "s long instead of " + seg.len.toFixed(3) + "s" };
  // posOff is reported, not fatal: a frame of position error is within tolerance but it is exactly
  // what opens a hole, and it was invisible until now.
  return { slack: off, posOff: posOff, at: s, end: e };
}

// The mirror of trimEnd, for the one case that needs it: a piece Premiere refuses to start on the
// requested frame at position 0, where asking earlier is impossible. Same shapes, same order.
function trimStart(item, atSeconds) {
  var t = makeTime(atSeconds);
  if (t) { try { item.start = t; return; } catch (e) {} }
  try { item.start = String(Math.round(atSeconds * TICKS_PER_SECOND)); return; } catch (e2) {}
  try { item.start = atSeconds; } catch (e3) {}
}

function trimEnd(item, atSeconds) {
  var t = makeTime(atSeconds);
  if (t) { try { item.end = t; return; } catch (e) {} }
  try { item.end = String(Math.round(atSeconds * TICKS_PER_SECOND)); return; } catch (e2) {}
  try { item.end = atSeconds; } catch (e3) {}
}

// ProjectItem.setInPoint/setOutPoint (public DOM) set the source range the next placement uses —
// the "trimmed sub-range" half of this strategy. Their mediaType argument is documented
// inconsistently across versions, so the shapes are tried and whichever one READS BACK correctly
// wins; a set that can't be read back counts as a failure, because placing with the wrong source
// range puts the wrong footage in the user's timeline.
// Sets the source range the next placement will use. Two lessons, one per run (2026-11-07):
//   - ORDER MATTERS. The project item still holds the previous span's range, so setting the new IN
//     point first can leave in > out — a degenerate range, which placed a one-frame clip instead of
//     an 11.879 s one. Setting OUT first avoids it as long as spans are placed in ascending order,
//     which they are; the opposite order is kept as a fallback for any caller that goes backwards.
//   - DO NOT CLEAR FIRST. clearInPoint/clearOutPoint take no mediaType and wiped the VIDEO in-point,
//     after which setting only mediaType 2 left overwriteClip reading an in-point of 0 and placing
//     the wrong footage. Whatever those two clear, it is not what mediaType 2 sets.
function setProjectItemInOut(projectItem, srcIn, srcOut) {
  if (!projectItem || typeof projectItem.setInPoint !== "function" || typeof projectItem.setOutPoint !== "function")
    return { ok: false, why: "it has no setInPoint/setOutPoint on this install: " + methodDump(projectItem) };
  var mediaTypes = [null, 4, 1, 2, 0], tried = [];
  for (var i = 0; i < mediaTypes.length; i++) {
    for (var order = 0; order < 2; order++) {
      var mt = mediaTypes[i], outFirst = (order === 0);
      try {
        if (mt === null) {
          if (outFirst) { projectItem.setOutPoint(srcOut); projectItem.setInPoint(srcIn); }
          else { projectItem.setInPoint(srcIn); projectItem.setOutPoint(srcOut); }
        } else if (outFirst) { projectItem.setOutPoint(srcOut, mt); projectItem.setInPoint(srcIn, mt); }
        else { projectItem.setInPoint(srcIn, mt); projectItem.setOutPoint(srcOut, mt); }
      } catch (e) { tried.push("mediaType " + mt + " threw: " + e); break; }
      var got = readProjectItemInOut(projectItem, mt);
      if (got.inSec !== null && got.outSec !== null &&
          Math.abs(got.inSec - srcIn) < 0.02 && Math.abs(got.outSec - srcOut) < 0.02)
        return { ok: true, mediaType: mt, outFirst: outFirst };
      tried.push("mediaType " + mt + (outFirst ? " (out first)" : " (in first)") + " read back as " + describeInOut(got));
    }
  }
  return { ok: false, why: "asked for " + srcIn.toFixed(3) + "–" + srcOut.toFixed(3) + "s; " + tried.join("; ") };
}

function readProjectItemInOut(projectItem, mediaType) {
  var inSec = null, outSec = null, mts = (mediaType === null || mediaType === undefined) ? [null, 4, 1, 2] : [mediaType];
  if (!projectItem || typeof projectItem.getInPoint !== "function") return { inSec: null, outSec: null };
  for (var i = 0; i < mts.length && inSec === null; i++) {
    try { inSec = anySeconds(mts[i] === null ? projectItem.getInPoint() : projectItem.getInPoint(mts[i])); } catch (e) {}
  }
  for (var j = 0; j < mts.length && outSec === null; j++) {
    try { outSec = anySeconds(mts[j] === null ? projectItem.getOutPoint() : projectItem.getOutPoint(mts[j])); } catch (e2) {}
  }
  return { inSec: inSec, outSec: outSec };
}

// The project item's in/out is the user's own source-monitor state; this strategy borrows it as a
// scratch register, so hand it back.
function restoreProjectItemInOut(plan) {
  if (!plan.saved || plan.saved.inSec === null || plan.saved.outSec === null) return;
  setProjectItemInOut(plan.projectItem, plan.saved.inSec, plan.saved.outSec);
}

// Item counts on every track this cut wasn't asked to touch, so a placement that scattered audio
// onto one of them can be reported rather than left as a surprise.
function otherTrackCounts(ctx) {
  var tracked = {}, counts = {};
  for (var i = 0; i < ctx.refs.length; i++) tracked[ctx.refs[i].type + "," + ctx.refs[i].index] = true;
  try {
    for (var vi = 0; vi < ctx.seq.videoTracks.numTracks; vi++)
      if (!tracked["video," + vi]) counts["video," + vi] = ctx.seq.videoTracks[vi].clips.numItems;
    for (var ai = 0; ai < ctx.seq.audioTracks.numTracks; ai++)
      if (!tracked["audio," + ai]) counts["audio," + ai] = ctx.seq.audioTracks[ai].clips.numItems;
  } catch (e) {}
  return counts;
}

// ------------------------------------------------------------------------------- diagnostics
// Read-only report on what the timeline-editing API on THIS install actually is. Everything here
// either reads a value or sets something trivially restorable (the playhead, which moves while you
// work anyway; the sequence in/out marks, which are put back). Nothing on the timeline is edited.
//
// Run this first and paste the output back: it turns the remaining guesses (does
// ProjectItem.setInPoint exist? does a QE track item have remove()? what does QE call the current
// time?) into facts for the price of one round, and unlike a real cut it can't leave a half-edited
// sequence behind.
function autocutProbeEdit() {
  try {
    var seq = app.project.activeSequence;
    if (!seq) return "ERR|No active sequence.";
    app.enableQE();
    if (typeof qe === "undefined" || !qe.project) return "ERR|Premiere's QE scripting bridge is unavailable (app.enableQE() failed).";
    var qeSeq = qe.project.getActiveSequence();
    if (!qeSeq) return "ERR|QE could not get the active sequence.";
    try { qeSeq.makeCurrent(); } catch (e) {}

    var ctx = { seq: seq, qeSeq: qeSeq, refs: [], cuts: [], fps: sequenceFps(seq) };
    ctx.frame = ctx.fps ? 1 / ctx.fps : 0.04;
    var out = [];
    out.push("sequence \"" + seq.name + "\": " + ctx.fps.toFixed(4) + " fps, " + sequenceDuration(seq).toFixed(3) + "s, " +
             seq.videoTracks.numTracks + " video / " + seq.audioTracks.numTracks + " audio track(s)");

    // Deliberately not the full picker: nothing gets exported here, this has to stay instant.
    var picked = pickFrom(clipsOf(seq), seq) || soleVideoItem(seq);
    if (!picked) {
      out.push("no track item found to probe — select a clip in the timeline for the item-level part");
    } else {
      var item = picked.item, ref = { type: picked.trackType, index: picked.trackIndex };
      ctx.refs = [ref];
      var s = item.start.seconds, e = item.end.seconds, pin = item.inPoint.seconds, pout = item.outPoint.seconds;
      out.push("clip \"" + item.name + "\" on " + refName(ref) + ": timeline " + s.toFixed(3) + "–" + e.toFixed(3) + "s, source " +
               pin.toFixed(3) + "–" + pout.toFixed(3) + "s, speed " + ((e - s) ? ((pout - pin) / (e - s)).toFixed(4) : "?"));
      var track = publicTrackOf(ctx, ref), qeTrack = qeTrackOf(ctx, ref), mid = (s + e) / 2;

      out.push("playhead: " + describePark(parkPlayhead(ctx, mid)));

      var savedInOut = readSequenceInOut(ctx);
      var third = s + (e - s) / 3, twoThirds = s + 2 * (e - s) / 3;
      var gate = setSequenceInOut(ctx, third, twoThirds);
      out.push("sequence in/out: " + (gate.ok ? "set and read back (way " + gate.way + ") — the extract strategy is usable" : "NOT verifiable — " + gate.why));
      if (savedInOut.inSec !== null && savedInOut.outSec !== null) setSequenceInOut(ctx, savedInOut.inSec, savedInOut.outSec);

      var wasTargeted = null, targeted = false;
      try { wasTargeted = track.isTargeted(); } catch (e2) {}
      try { track.setTargeted(true, true); targeted = (track.isTargeted() === true); } catch (e3) {}
      if (wasTargeted !== null) { try { track.setTargeted(wasTargeted, true); } catch (e4) {} }
      out.push("track targeting: was " + wasTargeted + ", setTargeted(true) " + (targeted ? "works" : "did not take"));
      out.push("project item in/out readback: " + describeInOut(readProjectItemInOut(item.projectItem, null)));

      out.push("public Track: " + methodDump(track));
      out.push("public TrackItem: " + methodDump(item));
      out.push("public ProjectItem: " + methodDump(item.projectItem));
      out.push("QE Track (" + (qeTrack ? qeTrack.numItems + " items incl. gaps" : "unavailable") + "): " + methodDump(qeTrack));
      if (qeTrack) {
        out.push("QE items: " + qeItemsSummary(qeTrack));
        var qidx = qeIndexAt(qeTrack, mid, 0.004);
        var qi = qeTrack.numItems ? qeTrack.getItemAt(qidx < 0 ? 0 : qidx) : null;
        out.push("QE TrackItem: " + methodDump(qi) + " || values " + qeDescribe(qi));
      }
    }
    out.push("public Sequence: " + methodDump(seq));
    out.push("QE Sequence: " + methodDump(qeSeq));
    return "OK|" + out.join("\n");
  } catch (e) { return "ERR|" + e; }
}

// Everything an object will admit to. ExtendScript's reflection sees natively-implemented methods
// that a plain for..in misses (confirmed 2026-11-05: for..in on a QE Track omitted getItemAt and
// remove, both real); for..in sees plain data properties reflection doesn't always list. Neither
// alone is complete, so both are printed. Method PARAMETERS are not: MethodReflectionInfo.parameters
// is empty for every QE method on this install (confirmed 2026-11-06), which is why argument shapes
// here are tried and verified rather than looked up.
function methodDump(obj) {
  if (obj === null || obj === undefined) return "(none)";
  var names = qeReflectMethodNames(obj), fns = [], data = [];
  for (var k in obj) {
    try { (typeof obj[k] === "function" ? fns : data).push(k); } catch (e) {}
  }
  return "reflect:[" + names.join(",") + "] for-in-methods:[" + fns.join(",") + "] for-in-data:[" + data.join(",") + "]";
}

function qeReflectMethodNames(obj) {
  var names = [];
  try {
    if (obj && obj.reflect && obj.reflect.methods) {
      var methods = obj.reflect.methods;
      for (var i = 0; i < methods.length; i++) { try { names.push(String(methods[i].name)); } catch (e) {} }
    }
  } catch (e2) {}
  return names;
}

function qeMethodDump(qeTrack, qeSeq) {
  var live = "";
  try { live = " || live: CTI=" + qeDescribe(qeSeq.CTI) + " inPoint=" + qeDescribe(qeSeq.inPoint) + " outPoint=" + qeDescribe(qeSeq.outPoint); } catch (e) {}
  return "QE track {" + methodDump(qeTrack) + "} || QE sequence {" + methodDump(qeSeq) + "}" + live;
}

// What QE thinks is on a track, gaps included, for error messages — the public DOM doesn't show the
// Empty items, and they're half of what goes wrong here.
function qeItemsSummary(qeTrack) {
  var parts = [];
  try {
    for (var i = 0; i < qeTrack.numItems && i < 40; i++) {
      var qi = qeTrack.getItemAt(i);
      parts.push(i + ":" + (qi.type ? qi.type : "?") + " " + secStr(qeSeconds(qi.start)) + "–" + secStr(qeSeconds(qi.end)));
    }
    if (qeTrack.numItems > 40) parts.push("… and " + (qeTrack.numItems - 40) + " more");
  } catch (e) { parts.push("(unreadable: " + e + ")"); }
  return "[" + parts.join(", ") + "]";
}

function secStr(v) { return v === null ? "?" : v.toFixed(3) + "s"; }

// Index of the live QE item covering time t (half-open [start,end)), or -1. Re-scans every call
// since the track mutates underneath this.
function qeIndexAt(qeTrack, t, tol) {
  for (var i = 0; i < qeTrack.numItems; i++) {
    var qi = qeTrack.getItemAt(i), s = qeSeconds(qi.start), e = qeSeconds(qi.end);
    if (s === null || e === null) continue;
    if (t >= s - tol && t < e - tol) return i;
  }
  return -1;
}

// QE Time fields are undocumented. Confirmed by live diagnostic (2026-11-05, Premiere on macOS):
// {frames, secs, ticks, timecode} — note .secs, NOT the public DOM's .seconds. Checking .seconds
// too costs nothing and guards against a version where it differs.
function qeSeconds(v) {
  if (v === null || v === undefined) return null;
  if (typeof v === "number") return v;
  if (typeof v === "object") {
    if (typeof v.secs === "number") return v.secs;
    if (typeof v.seconds === "number") return v.seconds;
  }
  var f = parseFloat(v);
  return isNaN(f) ? null : f;
}

// Human-readable dump of a QE value for error messages, since ExtendScript has no JSON to lean on.
function qeDescribe(v) {
  if (v === null || v === undefined) return String(v);
  var t = typeof v;
  if (t !== "object") return t + ":" + v;
  var parts = [];
  for (var k in v) {
    try { parts.push(k + "=" + v[k]); } catch (e) { parts.push(k + "=<unreadable>"); }
  }
  return "object{" + parts.join(",") + "}";
}

// ============================================================ retakes (review, not automatic)
// Retake candidates are reviewed by a human: nothing here cuts anything. The panel asks the service
// for ranked candidates, these three functions put them on the timeline and drive the playhead, and
// the removal itself goes through autocutCutInPlace like any other cut — in ONE call for everything
// the user accepted, because each removal shifts every later sequence time and a per-item cut would
// invalidate the positions still to come.
var RETAKE_MARK = "AutoCut retake";   // name prefix, so our markers can be found and cleared again

// Premiere's public MarkerCollection is undocumented for this purpose and has never been used on
// this install, so this verifies the count really changed rather than trusting the call.
function autocutMarkRetakes(payload) {
  try {
    var seq = app.project.activeSequence;
    if (!seq) return "ERR|no active sequence";
    if (!seq.markers) return "ERR|this Premiere build exposes no sequence.markers collection — " +
                             "stepping through the candidates still works, only the markers don't";
    var items = String(payload).split(";"), made = 0, before = -1;
    try { before = seq.markers.numMarkers; } catch (e) { before = -1; }
    for (var i = 0; i < items.length; i++) {
      if (!items[i]) continue;
      var f = items[i].split(",");
      var a = parseFloat(f[0]), b = parseFloat(f[1]), conf = f[2] || "", text = f[3] || "";
      if (!(a >= 0) || !(b > a)) continue;
      var m;
      try { m = seq.markers.createMarker(a); } catch (e2) {
        return "ERR|createMarker(" + a.toFixed(3) + ") threw: " + e2;
      }
      if (!m) return "ERR|createMarker returned nothing at " + a.toFixed(3) + "s";
      try { m.name = RETAKE_MARK + " (" + conf + ")"; } catch (e3) {}
      try { m.comments = text; } catch (e4) {}
      // A span marker shows the whole candidate rather than just its start, if end is settable.
      try { m.end = makeTime(b) || b; } catch (e5) {}
      made++;
    }
    var after = -1;
    try { after = seq.markers.numMarkers; } catch (e6) { after = -1; }
    if (before >= 0 && after >= 0 && after <= before)
      return "ERR|createMarker ran " + made + " time(s) without changing numMarkers (" + before +
             " -> " + after + ") — markers are not supported the way this assumes";
    return "OK|marked " + made + " candidate(s) on the timeline" +
           (before >= 0 ? " (markers " + before + " -> " + after + ")" : "");
  } catch (e) { return "ERR|" + e; }
}

function autocutClearRetakeMarkers() {
  try {
    var seq = app.project.activeSequence;
    if (!seq || !seq.markers) return "OK|nothing to clear";
    var removed = 0, guard = 0;
    // Walk from the first marker each time: deleting invalidates any cursor we were holding.
    while (guard++ < 2000) {
      var m = null, cur = null;
      try { cur = seq.markers.getFirstMarker(); } catch (e) { break; }
      while (cur) {
        var nm = "";
        try { nm = String(cur.name || ""); } catch (e2) {}
        if (nm.indexOf(RETAKE_MARK) === 0) { m = cur; break; }
        try { cur = seq.markers.getNextMarker(cur); } catch (e3) { cur = null; }
      }
      if (!m) break;
      try { seq.markers.deleteMarker(m); removed++; } catch (e4) { break; }
    }
    return "OK|cleared " + removed + " marker(s)";
  } catch (e) { return "ERR|" + e; }
}

// Parks the playhead at a candidate and brackets it with the sequence in/out, so the user can play
// just that bit. Both calls are the ones already confirmed on this install (setPlayerPosition with a
// ticks string; the PUBLIC setInPoint/setOutPoint in seconds).
function autocutGotoRetake(startSeconds, endSeconds) {
  try {
    var seq = app.project.activeSequence;
    if (!seq) return "ERR|no active sequence";
    var a = parseFloat(startSeconds), b = parseFloat(endSeconds);
    if (!(a >= 0) || !(b > a)) return "ERR|bad range";
    try { seq.setPlayerPosition(String(Math.round(a * TICKS_PER_SECOND))); }
    catch (e) { return "ERR|could not move the playhead: " + e; }
    try { seq.setInPoint(a); seq.setOutPoint(b); } catch (e2) {}
    var at = -1;
    try { at = seq.getPlayerPosition().seconds; } catch (e3) {}
    if (at >= 0 && Math.abs(at - a) > 0.1)
      return "ERR|the playhead went to " + at.toFixed(3) + "s instead of " + a.toFixed(3) + "s";
    return "OK|" + (at >= 0 ? at.toFixed(3) : a.toFixed(3));
  } catch (e) { return "ERR|" + e; }
}
