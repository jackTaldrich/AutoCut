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

  $("token").value = store.get("autocut.token");
  $("path").value = store.get("autocut.path");

  function health() {
    fetch(BASE + "/health").then(function (r) { return r.json(); }).then(function (j) {
      $("status").textContent = "Service running (v" + j.version + ")";
    }).catch(function () {
      $("status").innerHTML = '<span class="err">Service not running. Start it: python -m autocut serve</span>';
    });
  }
  health(); setInterval(health, 5000);

  $("pick").onclick = function () {
    host("autocutSelectedPath()", function (r) {
      var i = (r || "").indexOf("|");
      var tag = r.slice(0, i), val = r.slice(i + 1);
      if (tag === "OK") { $("path").value = val; store.set("autocut.path", val); log("Using " + val); }
      else log(val, "err");
    });
  };

  function poll(id, done) {
    fetch(BASE + "/jobs/" + id, { headers: auth() }).then(function (r) { return r.json(); }).then(function (j) {
      $("fill").style.width = Math.round((j.progress || 0) * 100) + "%";
      log((j.stage || "") + ": " + (j.message || ""));
      if (j.status === "done") return done(null, j.result);
      if (j.status === "error") return done(j.error || "failed");
      setTimeout(function () { poll(id, done); }, 800);
    }).catch(function (e) { done(String(e)); });
  }

  $("go").onclick = function () {
    var path = $("path").value.trim();
    if (!path) return log("Pick a clip or paste a file path.", "err");
    store.set("autocut.token", $("token").value.trim()); store.set("autocut.path", path);
    var options = { render: false, max_pause: parseFloat($("maxp").value), keep_pause: parseFloat($("keepp").value) };
    var prompt = $("prompt").value.trim();
    if (prompt) options.prompt = prompt;
    $("go").disabled = true; $("fill").style.width = "0%"; log("Submitting…");
    fetch(BASE + "/plan", { method: "POST", headers: auth(), body: JSON.stringify({ path: path, options: options }) })
      .then(function (r) { return r.json().then(function (j) { return { ok: r.ok, j: j }; }); })
      .then(function (x) {
        if (!x.ok) throw new Error(x.j.error || "request rejected");
        poll(x.j.id, function (err, res) {
          $("go").disabled = false;
          if (err) return log("Failed: " + err, "err");
          var xml = res.files.xml.replace(/\\/g, "/");
          host('autocutImport("' + xml.replace(/"/g, '\\"') + '")', function (r) {
            var w = (res.warnings || []).length;
            if (r.indexOf("OK|") === 0)
              log("Imported. " + res.cut_count + " cuts, " + res.original_duration.toFixed(1) + "s → " + res.new_duration.toFixed(1) + "s. " +
                  "Open the new sequence in the Project panel." + (w ? "\n" + w + " warning(s); read " + res.files.report : ""), w ? "warn" : "");
            else log("Cut planned but import failed: " + r.slice(4) + "\nFile: " + res.files.xml, "err");
          });
        });
      }).catch(function (e) { $("go").disabled = false; log(String(e.message || e), "err"); });
  };
})();
