// Metacheck reports: on a preprint's page, a button in the bottom right corner
// that opens Metacheck's report on that preprint, when the server's Metacheck
// site has one (it reads the site's data/index.json). Nothing is shown otherwise.
//
// Servers and their pages:
//   PsyArXiv, MetaArXiv, SocArXiv, EdArXiv: osf.io/preprints/<server>/<id>
//     (PsyArXiv also www.psyarxiv.org/preprint/<id>/v<version>, where osf.io's
//     PsyArXiv pages now lead, and /preprints/<id>); OSF's short links
//     osf.io/<id> do not say the server, so all four lists are searched.
//     <id> with or without its version ending (jc6rp_v1 or jc6rp).
//   medRxiv: www.medrxiv.org/content/<DOI prefix>/<id>v<version>
//   EcoEvoRxiv: ecoevorxiv.org/repository/view/<id>/ (no version in the address)
//   SportRxiv: sportrxiv.org/index.php/server/preprint/view/<id> (idem)
// Without a version in the address, the newest version checked is shown.
// These sites can change the address without loading a new page, so the
// address is checked every second.
(function () {
  "use strict";

  var SITES = {
    psyarxiv:   "https://lakens.github.io/psyarxiv_metacheck/",
    metaarxiv:  "https://lakens.github.io/metaarxiv_metacheck/",
    socarxiv:   "https://lakens.github.io/socarxiv_metacheck/",
    edarxiv:    "https://lakens.github.io/edarxiv_metacheck/",
    medrxiv:    "https://lakens.github.io/medrxiv_metacheck/",
    ecoevorxiv: "https://lakens.github.io/ecoevorxiv_metacheck/",
    sportrxiv:  "https://lakens.github.io/sportrxiv_metacheck/"
  };
  var OSF_SERVERS = ["psyarxiv", "metaarxiv", "socarxiv", "edarxiv"];

  // The preprint in an address: {servers: [...], base: "jc6rp", version: 1},
  // version null when the address has none; null when the address is not a
  // preprint's. servers lists the sites whose list may hold it.
  function preprintId(href) {
    var u;
    try { u = new URL(href); } catch (e) { return null; }
    var path = u.pathname, host = u.hostname, m, servers;
    if (host === "osf.io") {
      m = path.match(/^\/preprints\/([a-z]+)\/([a-z0-9]+)(?:_v(\d+))?(?:\/|$)/i);
      if (m) {
        var s = m[1].toLowerCase();
        if (OSF_SERVERS.indexOf(s) < 0) return null;
        return make([s], m[2], m[3]);
      }
      m = path.match(/^\/([a-z0-9]{5})(?:_v(\d+))?\/?$/i);
      return m ? make(OSF_SERVERS.slice(), m[1], m[2]) : null;
    }
    // PsyArXiv's own site (December 2026: osf.io's PsyArXiv pages lead there):
    // /preprint/<id>/v<version>, /preprints/<id>_v<version>, /<id>_v<version>
    if (host === "www.psyarxiv.org" || host === "psyarxiv.org" || host === "next.psyarxiv.org") {
      m = path.match(/^\/preprints?\/([a-z0-9]+)(?:_v(\d+))?(?:\/v(\d+))?(?:\/|$)/i);
      if (m) return make(["psyarxiv"], m[1], m[2] || m[3]);
      m = path.match(/^\/([a-z0-9]{5})(?:_v(\d+))?\/?$/i);
      return m ? make(["psyarxiv"], m[1], m[2]) : null;
    }
    if (host === "www.medrxiv.org" || host === "medrxiv.org") {
      m = path.match(/^\/content\/(?:10\.\d+\/)?(\d{4}\.\d{2}\.\d{2}\.\d{6,})(?:v(\d+))?(?:[./?#]|$)/);
      return m ? make(["medrxiv"], m[1], m[2]) : null;
    }
    if (host === "ecoevorxiv.org" || host === "www.ecoevorxiv.org") {
      m = path.match(/^\/repository\/view\/(\d+)(?:\/|$)/);
      return m ? make(["ecoevorxiv"], m[1], null) : null;
    }
    if (host === "sportrxiv.org" || host === "www.sportrxiv.org") {
      m = path.match(/^\/index\.php\/server\/preprint\/view\/(\d+)(?:\/|$)/);
      return m ? make(["sportrxiv"], m[1], null) : null;
    }
    return null;
  }
  function make(servers, base, version) {
    return { servers: servers, base: String(base).toLowerCase(), version: version ? parseInt(version, 10) : null };
  }

  // The report for a preprint in one site's list: that version's when there
  // is one, else the newest version checked. {paper, exact} or null. Versions
  // without a report page (report_page false: the server could not make it)
  // are passed over.
  function findReport(papers, id) {
    var same = (papers || []).filter(function (p) {
      var base = p.base_id || String(p.id).split("_v")[0];
      return String(base).toLowerCase() === id.base && p.report_page !== false;
    });
    if (!same.length) return null;
    if (id.version !== null) {
      var exact = same.filter(function (p) { return p.version === id.version; })[0];
      if (exact) return { paper: exact, exact: true };
    }
    same.sort(function (a, b) { return b.version - a.version; });
    return { paper: same[0], exact: id.version === null };
  }

  // No check applied to the paper: every module's light "na" (grey on the
  // site; the same rule as the site's landing.js). The PubPeer check's "info"
  // (cited references with PubPeer comments) says nothing about the paper's
  // own practices, so it does not count.
  function noneApplied(p) {
    var lights = Object.keys(p.lights || {}).filter(function (k) {
      return !(k === "ref_pubpeer" && p.lights[k] === "info");
    }).map(function (k) { return p.lights[k]; });
    return lights.length > 0 && lights.every(function (l) { return l === "na"; });
  }

  // for the tests (node), which have no page
  if (typeof document === "undefined") {
    if (typeof module !== "undefined") {
      module.exports = { SITES: SITES, preprintId: preprintId, findReport: findReport, noneApplied: noneApplied };
    }
    return;
  }

  var lists = {};        // per server, its site's list, read once per page
  var shownFor = null;   // the address the button is for
  var hidden = {};       // addresses where the button was closed

  function list(server) {
    if (!lists[server]) {
      lists[server] = fetch(SITES[server] + "data/index.json")
        .then(function (r) { return r.ok ? r.json() : { papers: [] }; })
        .then(function (d) { return d.papers || []; })
        .catch(function () { lists[server] = null; return []; });
    }
    return lists[server];
  }

  // The first server (in id.servers' order) whose list has a report: {site, found} or null.
  function lookup(id) {
    return Promise.all(id.servers.map(list)).then(function (all) {
      for (var i = 0; i < all.length; i++) {
        var found = findReport(all[i], id);
        if (found) return { site: SITES[id.servers[i]], found: found };
      }
      return null;
    });
  }

  function removeButton() {
    var old = document.getElementById("metacheck-report-button");
    if (old) old.remove();
  }

  function showButton(hit, href) {
    removeButton();
    var found = hit.found, site = hit.site;
    var p = found.paper, grey = noneApplied(p);
    var host = document.createElement("div");
    host.id = "metacheck-report-button";
    // a shadow root keeps the page's styles out of the button, and the button's out of the page
    var root = host.attachShadow({ mode: "open" });
    var colour = grey ? "#8A8884" : "#2F6F1C", dark = grey ? "#6E6C68" : "#1E4A10";
    root.innerHTML =
      "<style>" +
      ".box{position:fixed;right:20px;bottom:20px;z-index:2147483647;display:flex;align-items:stretch;" +
      "font:600 15px/1.2 'Segoe UI',Arial,sans-serif;box-shadow:0 2px 10px rgba(0,0,0,.25);border-radius:6px;overflow:hidden}" +
      "a{display:flex;align-items:center;gap:8px;padding:9px 14px;background:" + colour + ";color:#fff;text-decoration:none}" +
      "a:hover{background:" + dark + "}" +
      "img{height:22px;width:auto;background:#fff;border-radius:3px;padding:1px}" +
      "button{border:0;background:" + dark + ";color:#fff;font:inherit;cursor:pointer;padding:0 10px}" +
      "</style>" +
      "<div class='box'><a target='_blank' rel='noopener'><img alt=''><span></span></a>" +
      "<button type='button' aria-label='Hide' title='Hide'>×</button></div>";
    var a = root.querySelector("a");
    a.href = site + p.id + "/";
    a.title = grey ? "None of the Metacheck modules applied to this preprint"
                   : "Open Metacheck's report on this preprint";
    root.querySelector("img").src = site + "images/logo.png";
    root.querySelector("span").textContent =
      found.exact ? "Metacheck report" : "Metacheck report (version " + p.version + ")";
    root.querySelector("button").addEventListener("click", function () {
      hidden[href] = true;
      removeButton();
    });
    document.documentElement.appendChild(host);
  }

  function check() {
    var href = location.href;
    if (href === shownFor) return;
    shownFor = href;
    var id = preprintId(href);
    if (!id || hidden[href]) { removeButton(); return; }
    lookup(id).then(function (hit) {
      if (location.href !== href) return;          // the page changed meanwhile
      if (hit) showButton(hit, href); else removeButton();
    });
  }

  check();
  setInterval(check, 1000);
})();
