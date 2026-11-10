(function () {
  var BASE = "http://127.0.0.1:8765";
  var $ = function (id) { return document.getElementById(id); };
  var host = function (script, cb) {
    if (window.__adobe_cep__) window.__adobe_cep__.evalScript(script, cb);
    else cb("ERR|Not running inside Premiere");
  };
  var store = {
    get: function (k) { try { return localStorage.getItem(k) || ""; } catch (e) { return ""; } },
    set: function (k, v) { try { localStorage.setItem(k, v); } catch (e) {} }
  };
  function log(msg, cls) { var d = $("log"); d.className = cls || ""; d.textContent = msg; }
  function auth() { return { "Authorization": "Bearer " + $("token").value.trim(), "Content-Type": "application/json" }; }
  function parsed(r) { var i = (r || "").indexOf("|"); return { tag: r.slice(0, i), val: r.slice(i + 1) }; }

  // A sequence that has already been cut holds the same source as MANY pieces, so a single offset
  // no longer turns a time in the analysed audio into a time on the timeline. Each piece carries
  // its own, and a time that falls in a gap between pieces was removed by an earlier pass.
  function parsePieces(str) {
    var out = [];
    if (!str) return out;
    var rows = str.split(";");
    for (var i = 0; i < rows.length; i++) {
      var f = rows[i].split(",");
      if (f.length === 4) out.push({ seqStart: parseFloat(f[0]), seqEnd: parseFloat(f[1]),
                                     srcIn: parseFloat(f[2]), srcOut: parseFloat(f[3]) });
    }
    return out;
  }

  // One place that knows the field layout of autocutSelectedClipInfo, or null if it can't be read.
  function readClip(val) {
    var f = val.split("\x01");
    if (f.length < 10) return null;
    return {
      path: f[0], trackType: f[1], trackIndex: parseInt(f[2], 10),
      seqStart: parseFloat(f[3]), seqEnd: parseFloat(f[4]), clipIn: parseFloat(f[5]), clipOut: parseFloat(f[6]),
      // "type,index;..." of every other track item sharing this clip's bounds (its linked audio)
      tracksPayload: f[1] + "," + f[2] + (f[7] ? ";" + f[7] : ""),
      fpsOverride: f[8] ? parseFloat(f[8]) : null,
      // set when the clip is a nested sequence: it still has to be rendered before it can be analysed
      nested: f[9],
      // one entry per piece of that sequence on this timeline — several once it has been cut once
      pieces: parsePieces(f[10])
    };
  }

  // The span of source the timeline still shows, across all pieces. `clipIn`/`clipOut` describe
  // only the piece reported as "the clip", so on an already-cut sequence they would scope the
  // analysis to the first piece and everything after it would go unexamined.
  function srcWindow(c) {
    if (!c.pieces || !c.pieces.length) return [c.clipIn, c.clipOut];
    var lo = c.pieces[0].srcIn, hi = c.pieces[0].srcOut;
    for (var i = 1; i < c.pieces.length; i++) {
      if (c.pieces[i].srcIn < lo) lo = c.pieces[i].srcIn;
      if (c.pieces[i].srcOut > hi) hi = c.pieces[i].srcOut;
    }
    return [lo, hi];
  }

  // source seconds -> sequence seconds, or null when that moment is no longer on the timeline.
  function toSeq(clipObj, t) {
    var ps = clipObj.pieces;
    if (!ps || !ps.length) return t + (clipObj.seqStart - clipObj.clipIn);   // uncut: one offset
    for (var i = 0; i < ps.length; i++)
      if (t >= ps[i].srcIn - 1e-6 && t <= ps[i].srcOut + 1e-6)
        return ps[i].seqStart + (t - ps[i].srcIn);
    return null;
  }

  // Both ends have to land in the SAME piece, or the range spans material that is already gone.
  function toSeqRange(clipObj, a, b) {
    var ps = clipObj.pieces;
    if (!ps || !ps.length) return [toSeq(clipObj, a), toSeq(clipObj, b)];
    for (var i = 0; i < ps.length; i++)
      if (a >= ps[i].srcIn - 1e-6 && b <= ps[i].srcOut + 1e-6)
        return [ps[i].seqStart + (a - ps[i].srcIn), ps[i].seqStart + (b - ps[i].srcIn)];
    return null;
  }

  // --- shell: a gallery of tools, and one tool at a time --------------------------------------
  function show(tool, which) {
    $("home").hidden = !!tool;
    $("tool").hidden = which !== "trim";
    $("takes").hidden = which !== "takes";
    $("ai").hidden = which !== "ai";
    $("back").hidden = !tool;
    $("title").textContent = tool || "AutoCut";
    // The home screen stays a gallery and nothing else; the token only surfaces inside a tool, and
    // only when it is actually missing.
    $("settings").hidden = !(tool && !$("token").value.trim());
  }
  $("tool-trim").onclick = function () { show("Cut pauses & fillers", "trim"); };
  $("tool-takes").onclick = function () { show("Retakes & stutters", "takes"); };
  $("tool-ai").onclick = function () { show("AI edit", "ai"); };
  $("back").onclick = function () { show(null, null); };
  $("gear").onclick = function () { $("settings").hidden = !$("settings").hidden; };

  $("token").value = store.get("autocut.token");
  $("token").onchange = function () { store.set("autocut.token", $("token").value.trim()); };

  function health() {
    fetch(BASE + "/health").then(function (r) { return r.json(); }).then(function () {
      $("dot").className = "dot"; $("dot").title = "service running";
    }).catch(function () {
      $("dot").className = "dot off"; $("dot").title = "service not running: autocut serve";
    });
  }
  health(); setInterval(health, 5000);

  // --- the clip ---------------------------------------------------------------------------------
  var clip = null;

  function clearClip(msg) {
    clip = null; $("go").disabled = true;
    $("clip").className = "clip"; $("clip").textContent = msg || "No clip selected";
  }

  $("pick").onclick = function () {
    host("autocutSelectedClipInfo()", function (r) {
      var p = parsed(r);
      if (p.tag !== "OK") { clearClip(); return log(p.val, "err"); }
      clip = readClip(p.val);
      if (!clip) { clearClip(); return log("Could not read the selected clip.", "err"); }
      var len = clip.clipOut - clip.clipIn;
      var mins = Math.floor(len / 60) + ":" + ("0" + Math.round(len % 60)).slice(-2);
      $("clip").className = "clip set";
      $("clip").textContent = (clip.nested || clip.path.replace(/^.*\//, "")) + "  ·  " + mins;
      $("go").disabled = false;
      log("");
    });
  };

  // --- the job ----------------------------------------------------------------------------------
  // A reply with no status is an error from the service (bad token, or a job it no longer has),
  // and no amount of polling will turn it into a result.
  function lostJob(j) {
    if (j.error === "no such job") return "The service no longer has this job, most likely because it restarted. Run it again.";
    return j.error || "The service sent back something unreadable.";
  }

  function poll(id, done, fill, say) {
    fetch(BASE + "/jobs/" + id, { headers: auth() }).then(function (r) { return r.json(); }).then(function (j) {
      if (!j.status) return done(lostJob(j));
      $(fill || "fill").style.width = Math.round((j.progress || 0) * 100) + "%";
      (say || log)(j.message || j.stage || "");
      if (j.status === "done") return done(null, j.result);
      if (j.status === "error") return done(j.error || "failed");
      setTimeout(function () { poll(id, done, fill, say); }, 800);
    }).catch(function (e) { done(String(e)); });
  }

  function submitPlan(path, options, done, fill, say) {
    store.set("autocut.token", $("token").value.trim());
    fetch(BASE + "/plan", { method: "POST", headers: auth(), body: JSON.stringify({ path: path, options: options }) })
      .then(function (r) { return r.json().then(function (j) { return { ok: r.ok, j: j }; }); })
      .then(function (x) {
        if (!x.ok) throw new Error(x.j.error || "request rejected");
        poll(x.j.id, done, fill, say);
      }).catch(function (e) { done(String(e.message || e)); });
  }

  // A nested sequence has to be rendered before it can be analysed. That happens HERE, on the way
  // into the job, rather than when the clip was picked — it takes minutes on a long sequence.
  function withSource(cb) {
    if (clip.path) return cb(null, clip.path);
    log("Rendering " + clip.nested + "… (once per version of the sequence)");
    host("autocutExportNested(" + JSON.stringify(clip.nested) + ")", function (r) {
      var p = parsed(r);
      if (p.tag !== "OK") return cb(p.val);
      var f = p.val.split("\x01");
      clip.path = f[0];
      // Which export preset Premiere gave us is worth seeing: an audio-only one is a few hundred MB
      // and seconds, a full-AV fallback is tens of GB and minutes.
      if (f[2]) log("Rendered via " + f[2] + ". Transcribing…");
      cb(null, clip.path);
    });
  }

  function clippingLine(e) {
    return "clipping check: beside a cut, loudest average " + e.db.toFixed(0) + " dB (floor " +
           e.threshold_db.toFixed(0) + "), loudest instant " + e.peak_db.toFixed(0) + " dB (floor " +
           e.peak_threshold_db.toFixed(0) + ")" +
           (e.clean ? " — clean" : " — ABOVE at " + e.at.toFixed(1) + "s / " + e.peak_at.toFixed(1) + "s");
  }

  function summary(res) {
    var out = [], f = res.fillers;
    if (res.removed_by_kind) {
      var kinds = [];
      for (var k in res.removed_by_kind) kinds.push(k.replace("_", " ") + " " + res.removed_by_kind[k].toFixed(1) + "s");
      if (kinds.length) out.push(kinds.sort().join(", "));
    }
    // removed / shortened / left apart: a shortened filler is still audible, so it is what you are
    // still hearing (and what Premiere still flags), not a detection failure.
    if (res.edge_safety) out.push(clippingLine(res.edge_safety));
    var st = res.stutters;
    if (st && st.found.length)
      out.push(st.found.length + " stutters found: " + st.removed + " removed, " + st.left + " left");
    if (f) out.push(f.found.length + " fillers found: " + f.removed + " removed, " + f.shortened +
                    " shortened (still audible), " + f.left + " left (no quiet edge to cut on)");
    return out.length ? "\n" + out.join("\n") : "";
  }

  $("go").onclick = function () {
    if (!clip) return log("Pick a clip first.", "err");
    $("go").disabled = true; $("fill").style.width = "0%";
    withSource(function (err, path) {
      if (err) { $("go").disabled = false; return log(err, "err"); }
      var win = srcWindow(clip);
      var options = {
        max_pause: parseFloat($("maxp").value), keep_pause: parseFloat($("keepp").value),
        render: false, write_files: false,
        clip_start: win[0], clip_end: win[1]
      };
      if (clip.fpsOverride) options.fps_override = clip.fpsOverride;
      submitPlan(path, options, function (jobErr, res) {
        if (jobErr) { $("go").disabled = false; return log(jobErr, "err"); }
        var cuts = res.cuts || [];
        if (!cuts.length) { $("go").disabled = false; return log("Nothing to cut in this clip."); }
        // source seconds -> sequence seconds, per piece. A cut whose range is no longer on the
        // timeline (an earlier pass removed it) is dropped rather than mapped to the wrong place.
        var mapped = [], dropped = 0;
        for (var ci2 = 0; ci2 < cuts.length; ci2++) {
          var rng = toSeqRange(clip, cuts[ci2].start, cuts[ci2].end);
          if (rng) mapped.push(rng); else dropped++;
        }
        if (!mapped.length) { $("go").disabled = false; return log("Everything this found has already been cut."); }
        var payload = mapped.map(function (r) { return r[0].toFixed(6) + "," + r[1].toFixed(6); }).join(";");
        log("Cutting " + mapped.length + " range(s)…" + (dropped ? " (" + dropped + " already gone)" : ""));
        host("autocutCutInPlace(" + JSON.stringify(payload) + "," + JSON.stringify(clip.tracksPayload) + ")", function (r) {
          var p = parsed(r);
          $("go").disabled = false;
          if (p.tag !== "OK") return log(p.val, "err");
          var warned = p.val.indexOf("WARNING") >= 0 || (res.warnings || []).length;
          log(mapped.length + " cuts, " + res.new_duration.toFixed(1) + "s kept." + summary(res) +
              (p.val.indexOf("WARNING") >= 0 ? "\n" + p.val : ""), warned ? "warn" : "");
          clearClip("Cut applied — pick again to re-cut");
        });
      });
    });
  };

  $("probe").onclick = function () {
    log("Reading Premiere's timeline API…");
    host("autocutProbeEdit()", function (r) {
      var p = parsed(r);
      log(p.val, p.tag === "OK" ? "" : "err");
    });
  };

  // --- retakes: detection, review, then ONE removal pass --------------------------------------
  // Each removal shifts every later sequence time, so applying them one at a time would invalidate
  // the positions still to come. Decisions are collected here and applied in a single call.
  var tclip = null, takes = [], chosen = {};

  function tlog(msg, cls) { var d = $("tlog"); d.className = cls || ""; d.textContent = msg; }

  function tclear(msg) {
    tclip = null; takes = []; chosen = {};
    $("tfind").disabled = true; $("tapply").disabled = true;
    $("tlist").innerHTML = ""; $("tsum").hidden = true; $("tactions").hidden = true;
    $("tclip").className = "clip"; $("tclip").textContent = msg || "No clip selected";
  }

  $("tpick").onclick = function () {
    host("autocutSelectedClipInfo()", function (r) {
      var p = parsed(r);
      if (p.tag !== "OK") { tclear(); return tlog(p.val, "err"); }
      tclip = readClip(p.val);
      if (!tclip) { tclear(); return tlog("Could not read the selected clip.", "err"); }
      $("tclip").className = "clip set";
      $("tclip").textContent = (tclip.nested || tclip.path.replace(/^.*\//, ""));
      $("tfind").disabled = false; tlog("");
    });
  };

  function renderTakes() {
    var list = $("tlist"); list.innerHTML = "";
    for (var i = 0; i < takes.length; i++) {
      (function (c, i) {
        var row = document.createElement("div");
        row.className = "take" + (chosen[i] ? " on" : "");
        var mins = Math.floor(c.start / 60) + ":" + ("0" + Math.floor(c.start % 60)).slice(-2);
        var mid = document.createElement("div");
        mid.className = "mid";
        mid.innerHTML = '<div class="meta"><span class="badge ' + c.confidence + '">' + c.confidence +
                        "</span>" + mins + " · " + c.words_removed + " words</div>" +
                        '<div class="txt"></div><div class="why"></div>';
        mid.querySelector(".txt").textContent = c.text;
        mid.querySelector(".why").textContent = c.why;
        var play = document.createElement("button");
        play.className = "sec"; play.textContent = "\u25B6";
        play.title = "park the playhead here and bracket it with in/out";
        play.onclick = function () {
          var rr = toSeqRange(tclip, c.start, c.end);
          if (!rr) return tlog("That take is no longer on the timeline — an earlier cut removed it.", "warn");
          host("autocutGotoRetake(" + rr[0] + "," + rr[1] + ")", function (r) {
            var p = parsed(r);
            tlog(p.tag === "OK" ? "playhead at " + p.val + "s — play it in Premiere" : p.val,
                 p.tag === "OK" ? "" : "err");
          });
        };
        var pick = document.createElement("button");
        pick.className = "bubble" + (chosen[i] ? " on" : "");
        pick.title = chosen[i] ? "selected for removal" : "select for removal";
        pick.setAttribute("role", "checkbox");
        pick.setAttribute("aria-checked", chosen[i] ? "true" : "false");
        pick.onclick = function () { chosen[i] = !chosen[i]; renderTakes(); };
        row.appendChild(pick); row.appendChild(play); row.appendChild(mid);
        list.appendChild(row);
      })(takes[i], i);
    }
    var n = 0;
    for (var k in chosen) if (chosen[k]) n++;
    $("tapply").disabled = !n;
    $("tapply").textContent = n ? "Remove " + n + " selected" : "Remove selected";
  }

  $("tfind").onclick = function () {
    if (!tclip) return tlog("Pick a clip first.", "err");
    $("tfind").disabled = true; $("tfill").style.width = "0%";
    var go = function (err, path) {
      if (err) { $("tfind").disabled = false; return tlog(err, "err"); }
      var twin = srcWindow(tclip);
      var options = { render: false, write_files: false, detect_retakes: true,
                      clip_start: twin[0], clip_end: twin[1] };
      if (tclip.fpsOverride) options.fps_override = tclip.fpsOverride;
      store.set("autocut.token", $("token").value.trim());
      fetch(BASE + "/plan", { method: "POST", headers: auth(), body: JSON.stringify({ path: path, options: options }) })
        .then(function (r) { return r.json().then(function (j) { return { ok: r.ok, j: j }; }); })
        .then(function (x) {
          if (!x.ok) throw new Error(x.j.error || "request rejected");
          (function poll2(id) {
            fetch(BASE + "/jobs/" + id, { headers: auth() }).then(function (r) { return r.json(); }).then(function (j) {
              if (!j.status) { $("tfind").disabled = false; return tlog(lostJob(j), "err"); }
              $("tfill").style.width = Math.round((j.progress || 0) * 100) + "%";
              if (j.status === "running" || j.status === "queued") { tlog(j.message || j.stage || ""); return setTimeout(function () { poll2(id); }, 800); }
              $("tfind").disabled = false;
              if (j.status === "error") return tlog(j.error || "failed", "err");
              // What an earlier pass already removed is not a candidate any more. The timeline's
              // own piece map says what is still there, which is a better record than anything we
              // could store: it stays true even if the user undoes or trims by hand afterwards.
              var all = (j.result && j.result.retakes) || [], already = 0;
              takes = []; chosen = {};
              for (var ai = 0; ai < all.length; ai++) {
                if (toSeqRange(tclip, all[ai].start, all[ai].end)) takes.push(all[ai]);
                else already++;
              }
              var hi = 0, med = 0;
              for (var i = 0; i < takes.length; i++) { if (takes[i].confidence === "high") hi++; else if (takes[i].confidence === "medium") med++; }
              $("tsum").hidden = false;
              $("tsum").textContent = takes.length + " candidates — " + hi + " high, " + med +
                " medium, " + (takes.length - hi - med) + " low. Nothing is cut until you choose." +
                (already ? "  (" + already + " more were already cut away by an earlier pass.)" : "");
              $("tactions").hidden = !takes.length;
              tlog(takes.length ? "Listen to each one before removing it: a verbatim repeat can be "
                                + "two cases being explained, not a retake." : "No repeated takes found.");
              renderTakes();
            }).catch(function (e) { $("tfind").disabled = false; tlog(String(e), "err"); });
          })(x.j.id);
        }).catch(function (e) { $("tfind").disabled = false; tlog(String(e.message || e), "err"); });
    };
    if (tclip.path) return go(null, tclip.path);
    tlog("Rendering " + tclip.nested + "… (once per version of the sequence)");
    host("autocutExportNested(" + JSON.stringify(tclip.nested) + ")", function (r) {
      var p = parsed(r);
      if (p.tag !== "OK") return go(p.val);
      tclip.path = p.val.split("\x01")[0];
      go(null, tclip.path);
    });
  };

  $("tmark").onclick = function () {
    var pay = [];
    for (var i = 0; i < takes.length; i++) {
      var rr = toSeqRange(tclip, takes[i].start, takes[i].end);
      if (!rr) continue;                       // already cut away by an earlier pass
      pay.push(rr[0].toFixed(6) + "," + rr[1].toFixed(6) + "," +
               takes[i].confidence + "," + takes[i].text.replace(/[,;]/g, " ").slice(0, 80));
    }
    host("autocutClearRetakeMarkers()", function () {
      host("autocutMarkRetakes(" + JSON.stringify(pay.join(";")) + ")", function (r) {
        var p = parsed(r);
        tlog(p.val, p.tag === "OK" ? "" : "err");
      });
    });
  };

  $("tallhigh").onclick = function () {
    chosen = {};
    for (var i = 0; i < takes.length; i++) if (takes[i].confidence === "high") chosen[i] = true;
    renderTakes();
  };
  $("tall").onclick = function () {
    // "Remove all of them", as asked for — but it says what it is doing, because the top-ranked
    // candidate on real material was a false positive (two cases being explained, not a retake).
    for (var i = 0; i < takes.length; i++) chosen[i] = true;
    tlog("All " + takes.length + " selected, low confidence included. The ranking buries repeated "
       + "terminology, but it cannot tell a restart from a deliberate parallel — check them.", "warn");
    renderTakes();
  };

  $("tapply").onclick = function () {
    var ranges = [], gone = 0;
    for (var i = 0; i < takes.length; i++) {
      if (!chosen[i]) continue;
      var rr = toSeqRange(tclip, takes[i].start, takes[i].end);
      if (rr) ranges.push(rr); else gone++;
    }
    if (!ranges.length) return tlog(gone ? "Those takes are already gone from the timeline." : "", gone ? "warn" : "");
    ranges.sort(function (a, b) { return a[0] - b[0]; });
    for (var k = 1; k < ranges.length; k++)
      if (ranges[k][0] < ranges[k - 1][1] - 1e-6)
        return tlog("Two selected removals overlap (" + ranges[k - 1][0].toFixed(2) + "s and " +
                    ranges[k][0].toFixed(2) + "s). Deselect one.", "err");
    var payload = ranges.map(function (r) { return r[0].toFixed(6) + "," + r[1].toFixed(6); }).join(";");
    $("tapply").disabled = true;
    tlog("Removing " + ranges.length + " take(s)…");
    host("autocutCutInPlace(" + JSON.stringify(payload) + "," + JSON.stringify(tclip.tracksPayload) + ")", function (r) {
      var p = parsed(r);
      if (p.tag !== "OK") { $("tapply").disabled = false; return tlog(p.val, "err"); }
      host("autocutClearRetakeMarkers()", function () {});
      tlog(p.val, p.val.indexOf("WARNING") >= 0 ? "warn" : "");
      tclear("Takes removed — pick again to review what is left");
    });
  };

  // --- AI edit: Claude proposes, the audio decides what can be cut, you decide what is ----------
  var aclip = null, ares = null, aprops = [], achosen = {};

  function alog(msg, cls) { var d = $("alog"); d.className = cls || ""; d.textContent = msg; }

  function aresetReview() {
    ares = null; aprops = []; achosen = {};
    $("alist").innerHTML = ""; $("asum").hidden = true; $("agroups").hidden = true; $("aactions").hidden = true;
    $("aapply").disabled = true;
  }

  // Where a proposal is on the timeline, for finding and marking it, never for cutting. With no cut
  // to go by, its two ends are placed separately: it may well run across an earlier cut, which is
  // the reason it has no cut, and that is exactly the proposal the editor still needs to see.
  function aspan(c) {
    if (c.cut) return toSeqRange(aclip, c.cut.start, c.cut.end);
    var a = toSeq(aclip, c.start), b = toSeq(aclip, c.end);
    return a === null || b === null ? null : [a, b];
  }

  function aclear(msg) {
    aclip = null; aresetReview();
    $("afind").disabled = true;
    $("aclip").className = "clip"; $("aclip").textContent = msg || "No clip selected";
  }

  $("apick").onclick = function () {
    host("autocutSelectedClipInfo()", function (r) {
      var p = parsed(r);
      if (p.tag !== "OK") { aclear(); return alog(p.val, "err"); }
      var c = readClip(p.val);
      if (!c) { aclear(); return alog("Could not read the selected clip.", "err"); }
      aresetReview();
      aclip = c;
      $("aclip").className = "clip set";
      $("aclip").textContent = aclip.nested || aclip.path.replace(/^.*\//, "");
      $("afind").disabled = false; alog("");
    });
  };

  // Each cut the review would make, in sequence seconds, as one sorted non-overlapping list. Two cuts
  // this close leave a sliver too short to place as its own piece; what sits between them is the
  // silence each one's edge has already verified, so closing it up removes nothing audible.
  var ASSEMBLE_GAP = 0.1;
  function mergeRanges(rs) {
    rs = rs.slice().sort(function (a, b) { return a[0] - b[0]; });
    var out = [];
    for (var i = 0; i < rs.length; i++) {
      var last = out[out.length - 1];
      if (last && rs[i][0] <= last[1] + ASSEMBLE_GAP) { if (rs[i][1] > last[1]) last[1] = rs[i][1]; }
      else out.push([rs[i][0], rs[i][1]]);
    }
    return out;
  }

  function isPauseKind(k) { return k === "pause" || k === "lead" || k === "trail"; }
  function plural(n, word) { return n + " " + word + (n === 1 ? "" : "s"); }

  function aranges() {
    var rs = [], i, r, base = (ares && ares.cuts) || [];
    for (i = 0; i < base.length; i++) {
      if (isPauseKind(base[i].kind) ? !$("ausepause").checked : !$("ausefiller").checked) continue;
      r = toSeqRange(aclip, base[i].start, base[i].end);
      if (r) rs.push(r);
    }
    for (i = 0; i < aprops.length; i++) {
      if (!achosen[i] || !aprops[i].cut) continue;
      r = toSeqRange(aclip, aprops[i].cut.start, aprops[i].cut.end);
      if (r) rs.push(r);
    }
    return mergeRanges(rs);
  }

  function arefresh() {
    var rs = aranges(), total = 0;
    for (var i = 0; i < rs.length; i++) total += rs[i][1] - rs[i][0];
    $("aapply").disabled = !rs.length;
    $("aapply").textContent = rs.length ? "Apply " + rs.length + " cuts (removes " + total.toFixed(1) + "s)" : "Apply";
  }

  function arow(c, i) {
    var row = document.createElement("div"), usable = !!c.cut;
    row.className = "take" + (achosen[i] ? " on" : "") + (usable ? "" : " blocked");
    var mins = Math.floor(c.start / 60) + ":" + ("0" + Math.floor(c.start % 60)).slice(-2);
    var mid = document.createElement("div");
    mid.className = "mid";
    var meta = document.createElement("div");
    meta.className = "meta";
    var badge = document.createElement("span");
    badge.className = "badge " + c.confidence;
    badge.textContent = c.confidence;
    meta.appendChild(badge);
    meta.appendChild(document.createTextNode(c.type.replace("_", " ") + " · " + mins));
    // Read as it will play: the removed words struck through, in the sentence they sit in.
    var txt = document.createElement("div");
    txt.className = "txt";
    var before = document.createElement("span"), gone = document.createElement("s"), after = document.createElement("span");
    before.className = after.className = "ctx";
    before.textContent = c.before ? "…" + c.before + " " : "";
    gone.textContent = c.text;
    after.textContent = c.after ? " " + c.after + "…" : "";
    txt.appendChild(before); txt.appendChild(gone); txt.appendChild(after);
    var why = document.createElement("div");
    why.className = "why";
    why.textContent = c.reason + (usable ? "" : " — no clean edge (" + c.why_not + "), so this one is yours to cut by hand");
    mid.appendChild(meta); mid.appendChild(txt); mid.appendChild(why);

    var play = document.createElement("button");
    play.className = "sec"; play.textContent = "▶";
    play.title = "park the playhead here and bracket it with in/out";
    play.onclick = function () {
      var rr = aspan(c);
      if (!rr) return alog("That is no longer on the timeline — an earlier cut removed it.", "warn");
      host("autocutGotoRetake(" + rr[0] + "," + rr[1] + ")", function (r) {
        var p = parsed(r);
        alog(p.tag === "OK" ? "playhead at " + p.val + "s — play it in Premiere" : p.val, p.tag === "OK" ? "" : "err");
      });
    };
    var pick = document.createElement("button");
    pick.className = "bubble" + (achosen[i] ? " on" : "");
    pick.title = usable ? (achosen[i] ? "selected for removal" : "select for removal") : "no clean edge to cut on";
    pick.setAttribute("role", "checkbox");
    pick.setAttribute("aria-checked", achosen[i] ? "true" : "false");
    pick.disabled = !usable;
    pick.onclick = function () { achosen[i] = !achosen[i]; arender(); };
    row.appendChild(pick); row.appendChild(play); row.appendChild(mid);
    return row;
  }

  function arender() {
    var list = $("alist"), top = list.scrollTop;
    list.innerHTML = "";
    for (var i = 0; i < aprops.length; i++) list.appendChild(arow(aprops[i], i));
    list.scrollTop = top;
    arefresh();
  }

  function acount(kindTest) {
    var n = 0, secs = 0, base = (ares && ares.cuts) || [];
    for (var i = 0; i < base.length; i++) {
      if (!kindTest(base[i].kind) || !toSeqRange(aclip, base[i].start, base[i].end)) continue;
      n++; secs += base[i].end - base[i].start;
    }
    return { n: n, secs: secs };
  }

  function ashow(res) {
    ares = res; aprops = []; achosen = {};
    var all = res.ai.proposals, high = 0, stuck = 0, i;
    for (i = 0; i < all.length; i++) {       // the service only returns words still on the timeline
      var c = all[i];
      // Only the plain mistakes start selected. The rest are one click away, after a listen.
      if (c.cut && c.confidence === "high") { achosen[aprops.length] = true; high++; }
      if (!c.cut) stuck++;
      aprops.push(c);
    }
    var lines = [];
    if (res.ai.summary) lines.push(res.ai.summary);
    lines.push(aprops.length + " removals proposed, " + high + " selected to start" +
               (stuck ? ", " + stuck + " with no clean edge" : "") +
               (res.ai.dropped ? " (" + res.ai.dropped + " unusable, ignored)" : "") + ". Nothing is cut until you apply.");
    if (res.ai.kept_pause_count) lines.push("Claude kept " + plural(res.ai.kept_pause_count, "pause") + " at full length.");
    if (res.edge_safety) lines.push(clippingLine(res.edge_safety));
    if (res.ai.cached) lines.push("Reused Claude's earlier answer for this transcript.");
    $("asum").hidden = false;
    $("asum").textContent = lines.join("\n");
    var p = acount(isPauseKind), f = acount(function (k) { return !isPauseKind(k); });
    $("apausetxt").textContent = "Trim " + plural(p.n, "pause") + " (" + p.secs.toFixed(1) + "s)";
    $("afillertxt").textContent = "Remove " + plural(f.n, "filler word") + " (" + f.secs.toFixed(1) + "s)";
    $("agroups").hidden = false;
    $("aactions").hidden = !aprops.length && !p.n && !f.n;
    alog(res.edge_safety && !res.edge_safety.clean ? "The clipping check found loud audio beside a cut — listen before applying." : "",
         res.edge_safety && !res.edge_safety.clean ? "warn" : "");
    arender();
  }

  $("ausepause").onchange = arefresh;
  $("ausefiller").onchange = arefresh;

  $("afind").onclick = function () {
    if (!aclip) return alog("Pick a clip first.", "err");
    aresetReview();
    $("afind").disabled = true; $("afill").style.width = "0%";
    var run = function (err, path) {
      if (err) { $("afind").disabled = false; return alog(err, "err"); }
      var win = srcWindow(aclip);
      var options = { render: false, write_files: false, ai_edit: true, clip_start: win[0], clip_end: win[1] };
      var said = $("aprompt").value.trim();
      if (said) options.prompt = said;
      if (aclip.fpsOverride) options.fps_override = aclip.fpsOverride;
      // What is really left on the timeline, so Claude isn't editing words that are already gone.
      if (aclip.pieces.length) options.pieces = aclip.pieces.map(function (p) { return [p.srcIn, p.srcOut]; });
      submitPlan(path, options, function (jobErr, res) {
        $("afind").disabled = false;
        if (jobErr) return alog(jobErr, "err");
        ashow(res);
      }, "afill", alog);
    };
    if (aclip.path) return run(null, aclip.path);
    alog("Rendering " + aclip.nested + "… (once per version of the sequence)");
    host("autocutExportNested(" + JSON.stringify(aclip.nested) + ")", function (r) {
      var p = parsed(r);
      if (p.tag !== "OK") return run(p.val);
      aclip.path = p.val.split("\x01")[0];
      run(null, aclip.path);
    });
  };

  $("aall").onclick = function () {
    for (var i = 0; i < aprops.length; i++) if (aprops[i].cut) achosen[i] = true;
    alog("All selected, low confidence included. Listen to the ones you haven't heard.", "warn");
    arender();
  };
  $("anone").onclick = function () { achosen = {}; alog(""); arender(); };

  $("amark").onclick = function () {
    var pay = [];
    for (var i = 0; i < aprops.length; i++) {
      var c = aprops[i], rr = aspan(c);
      if (rr) pay.push(rr[0].toFixed(6) + "," + rr[1].toFixed(6) + "," + c.confidence + "," + c.text.replace(/[,;]/g, " ").slice(0, 80));
    }
    if (!pay.length) return alog("Nothing to mark.");
    host("autocutClearRetakeMarkers()", function () {
      host("autocutMarkRetakes(" + JSON.stringify(pay.join(";")) + ")", function (r) {
        var p = parsed(r);
        alog(p.val, p.tag === "OK" ? "" : "err");
      });
    });
  };

  $("aapply").onclick = function () {
    var rs = aranges();
    if (!rs.length) return;
    var payload = rs.map(function (r) { return r[0].toFixed(6) + "," + r[1].toFixed(6); }).join(";");
    $("aapply").disabled = true;
    alog("Cutting " + rs.length + " range(s)…");
    host("autocutCutInPlace(" + JSON.stringify(payload) + "," + JSON.stringify(aclip.tracksPayload) + ")", function (r) {
      var p = parsed(r);
      if (p.tag !== "OK") { $("aapply").disabled = false; return alog(p.val, "err"); }
      host("autocutClearRetakeMarkers()", function () {});
      alog(p.val, p.val.indexOf("WARNING") >= 0 ? "warn" : "");
      aclear("Edit applied — pick again to review what is left");
    });
  };
})();