// The menu under the extension's icon: download the open article's XML (the
// publisher's own, and PubMed Central's, as separate files) or its PDF.
// The sources and checks are in sources.js. Keys are read from keys.json in
// this folder (made by make_keys.ps1; never committed: see .gitignore).
// Publishers behind Cloudflare (Wiley, SAGE, Taylor & Francis, ...) are read
// from a tab on the publisher's site, which carries this browser's session and
// TU/e access; the extension opens one in the background when needed and
// closes it again.
(function () {
  "use strict";
  var S = window.MetacheckSources;
  var TOOL = "metacheck-extension";
  var state = { tab: null, page: {} };

  // ---- small helpers ---------------------------------------------------------
  function $(id) { return document.getElementById(id); }
  function sleep(ms) { return new Promise(function (r) { setTimeout(r, ms); }); }
  function hostOf(u) { try { return new URL(u).hostname; } catch (e) { return ""; } }
  function ok(msg) { return { ok: true, msg: msg }; }
  function fail(msg, retry) { return { ok: false, msg: msg, retry: !!retry }; }
  function log(msg, cls) {
    var li = document.createElement("li");
    li.textContent = msg; if (cls) li.className = cls;
    $("log").insertBefore(li, $("log").firstChild);
    return li;
  }

  var keysP = null;
  function keys() {
    if (!keysP) {
      keysP = fetch(chrome.runtime.getURL("keys.json"))
        .then(function (r) { return r.ok ? r.json() : {}; })
        .catch(function () { return {}; });
    }
    return keysP;
  }

  // A request from the extension itself (no CORS limits for its hosts).
  function getText(url, opts) {
    return fetch(url, opts || {}).then(function (r) {
      return r.text().then(function (t) { return { status: r.status, text: t, url: r.url, type: r.headers.get("content-type") || "" }; });
    }).catch(function (e) { return { status: 0, text: "", url: url, type: "", error: String(e) }; });
  }
  function getBlob(url, opts) {
    return fetch(url, opts || {}).then(function (r) {
      return r.blob().then(function (b) { return { status: r.status, blob: b, url: r.url, type: r.headers.get("content-type") || "" }; });
    }).catch(function (e) { return { status: 0, blob: null, url: url, type: "", error: String(e) }; });
  }
  function isPdf(blob) {
    if (!blob || blob.size < 1000) return Promise.resolve(false);
    return blob.slice(0, 5).text().then(function (t) { return t === "%PDF-"; });
  }

  // Save a text or blob to the Downloads folder; resolves to the download's id.
  function save(data, name, type) {
    var blob = data instanceof Blob ? data : new Blob([data], { type: type });
    var url = URL.createObjectURL(blob);
    return chrome.downloads.download({ url: url, filename: name, conflictAction: "uniquify" })
      .then(function (id) { setTimeout(function () { URL.revokeObjectURL(url); }, 120000); return id; });
  }
  function saveXml(x, doi, what) {
    return save(S.withXmlHeader(x), S.fileName(doi, what, "xml"), "application/xml")
      .then(function () { return ok("Saved " + S.fileName(doi, what, "xml")); });
  }
  // Let the browser download a link itself (with its cookies), and wait for the outcome.
  function browserDownload(url, name) {
    return chrome.downloads.download({ url: url, filename: name, conflictAction: "uniquify" }).then(function (id) {
      var t0 = Date.now();
      function poll() {
        return chrome.downloads.search({ id: id }).then(function (items) {
          var it = items[0];
          if (it && it.state !== "in_progress") return it;
          if (Date.now() - t0 > 120000) return it;
          return sleep(500).then(poll);
        });
      }
      return poll();
    });
  }

  // ---- reading in a tab --------------------------------------------------------
  // Injected into a page: the DOI candidates and the PDF link it names.
  function pageInfo() {
    function metas(names) {
      var out = [];
      names.forEach(function (n) {
        document.querySelectorAll('meta[name="' + n + '" i], meta[property="' + n + '" i]').forEach(function (e) {
          if (e.content) out.push(e.content);
        });
      });
      return out;
    }
    var link = document.querySelector('a[href*="doi.org/10."]');
    var pdf = metas(["citation_pdf_url"])[0] || null;
    return {
      url: location.href,
      meta: metas(["citation_doi", "prism.doi", "bepress_citation_doi", "dc.identifier", "dc.identifier.doi", "dcterms.identifier"]),
      link: link ? link.href : null,
      pdf: pdf
    };
  }
  // Injected: a request from the page itself, with its cookies.
  function pageFetch(url, binary) {
    return fetch(url, { credentials: "include" }).then(function (r) {
      var type = r.headers.get("content-type") || "";
      if (!binary) return r.text().then(function (t) { return { status: r.status, text: t, type: type }; });
      return r.blob().then(function (b) {
        return new Promise(function (resolve) {
          var fr = new FileReader();
          fr.onload = function () { resolve({ status: r.status, dataUrl: fr.result, size: b.size, type: type }); };
          fr.onerror = function () { resolve({ status: r.status, dataUrl: null, size: b.size, type: type }); };
          fr.readAsDataURL(b);
        });
      });
    }).catch(function (e) { return { status: 0, text: "", error: String(e) }; });
  }
  function inTab(tabId, func, args) {
    return chrome.scripting.executeScript({ target: { tabId: tabId }, func: func, args: args || [] })
      .then(function (r) { return r && r[0] ? r[0].result : null; })
      .catch(function (e) { return { status: 0, text: "", error: String(e) }; });
  }

  // Do work(tabId, tabUrl) in a tab whose host passes test: the open tab when
  // useActive and it does, otherwise a new background tab opened at openUrl
  // (closed afterwards). work resolves to ok()/fail(); a fail with retry
  // (Cloudflare's check page, a 403) is tried again, 5 s apart, up to 6 times.
  function onSite(test, openUrl, work, useActive) {
    var first = (useActive && state.tab && test(hostOf(state.tab.url)))
      ? work(state.tab.id, state.tab.url) : Promise.resolve(null);
    return first.then(function (res) {
      if (res && res.ok) return res;
      return chrome.tabs.create({ url: openUrl, active: false }).then(function (tab) {
        var last = res, t0 = Date.now(), tries = 0, onHost = null;
        function step() {
          return chrome.tabs.get(tab.id).then(function (t) {
            // on the site, and loaded or there 3 s (some pages, such as SAGE's,
            // keep loading a part for good and never report "complete")
            var there = test(hostOf(t.url || ""));
            if (there && onHost === null) onHost = Date.now();
            var loaded = there && (t.status === "complete" || Date.now() - onHost > 3000);
            if (!loaded) {
              if (Date.now() - t0 > 60000) return last || fail("The page " + openUrl + " did not open on the publisher's site within a minute.");
              return sleep(500).then(step);
            }
            tries++;
            return work(t.id, t.url).then(function (r) {
              last = r;
              if (r.ok || !r.retry || tries >= 6) return r;
              return sleep(5000).then(step);
            });
          });
        }
        return step().finally(function () { chrome.tabs.remove(tab.id).catch(function () {}); });
      });
    });
  }

  // ---- Crossref and PubMed Central ------------------------------------------------
  function crossrefLinks(doi) {
    return getText("https://api.crossref.org/works/" + encodeURIComponent(doi)).then(function (r) {
      if (r.status !== 200) return [];
      try { return JSON.parse(r.text).message.link || []; } catch (e) { return []; }
    });
  }
  function pmcid(doi) {
    return getText("https://pmc.ncbi.nlm.nih.gov/tools/idconv/api/v1/articles/?format=json&tool=" + TOOL + "&ids=" + encodeURIComponent(doi))
      .then(function (r) {
        try { var rec = JSON.parse(r.text).records[0]; return rec && rec.pmcid ? rec.pmcid : null; } catch (e) { return null; }
      });
  }

  // The DOI of a ScienceDirect page, from the article number (PII) in its
  // address, through Elsevier's API (ScienceDirect's pages may name no DOI, or
  // show a check page); null when it is not such a page or there is no key.
  function sciencedirectDoi(url) {
    var m = (url || "").match(/^https:\/\/www\.sciencedirect\.com\/science\/article\/(?:abs\/)?pii\/([A-Z0-9]+)/i);
    if (!m) return Promise.resolve(null);
    return keys().then(function (K) {
      if (!K.elsevier) return null;
      return getText("https://api.elsevier.com/content/article/pii/" + m[1] + "?field=doi",
                     { headers: { "X-ELS-APIKey": K.elsevier, Accept: "application/json" } }).then(function (r) {
        try { return S.cleanDoi(JSON.parse(r.text)["full-text-retrieval-response"].coredata["prism:doi"]); } catch (e) { return null; }
      });
    });
  }

  // ---- the publisher's XML ---------------------------------------------------------
  function checked(x, doi, what) {
    var res = S.checkXml(x, doi);
    return res === "ok" ? saveXml(x, doi, what) : Promise.resolve(fail("Not saved: " + S.REASONS[res] + ".", res === "not_article_xml"));
  }
  // work() for onSite: read the XML at url from the tab
  function xmlFromTab(url, doi) {
    return function (tabId) {
      return inTab(tabId, pageFetch, [url, false]).then(function (r) {
        r = r || { status: 0, text: "" };
        if (r.status !== 200) return fail("The publisher answered " + (r.status || "nothing") + " for " + url + (r.error ? " (" + r.error + ")" : "") + ".", true);
        return checked(r.text, doi, "publisher");
      });
    };
  }

  function publisherXml(doi) {
    var route = S.publisherRoute(doi);
    return keys().then(function (K) {
      if (route.kind === "elsevier") {
        if (!K.elsevier) return fail("No Elsevier key: run make_keys.ps1 (it reads ELSEVIER_API_KEY).");
        return getText(route.url, { headers: { "X-ELS-APIKey": K.elsevier, Accept: "text/xml" } }).then(function (r) {
          if (r.status !== 200) return fail("Elsevier's service answered " + r.status + (r.status === 401 || r.status === 403 ? ": is this computer on the TU/e network or its VPN?" : "."));
          return checked(r.text, doi, "publisher");
        });
      }
      if (route.kind === "springer") {
        if (!K.springer_oa) return fail("No Springer Nature key: run make_keys.ps1 (it reads SPRINGER_OA_API_KEY).");
        return getText(route.url + "&api_key=" + encodeURIComponent(K.springer_oa)).then(function (r) {
          if (r.status !== 200) return fail("Springer Nature's service answered " + r.status + " (it allows about 500 requests a day).");
          var a = S.extractArticle(r.text);
          if (!a) return fail("Springer Nature's service has no XML of this article: it gives only open-access articles.");
          return checked(a, doi, "publisher");
        });
      }
      if (route.kind === "plain") {
        return getText(route.url).then(function (r) {
          return r.status === 200 ? checked(r.text, doi, "publisher") : fail("The publisher answered " + r.status + " for " + route.url + ".");
        });
      }
      if (route.kind === "frontiers") {
        return getText("https://doi.org/" + doi).then(function (r) {
          var u = S.frontiersXmlUrl(r.url);
          if (!u) return fail("The DOI did not lead to a Frontiers article page (" + r.url + ").");
          return getText(u).then(function (x) {
            return x.status === 200 ? checked(x.text, doi, "publisher") : fail("Frontiers answered " + x.status + " for " + u + ".");
          });
        });
      }
      if (route.kind === "browser") {
        return onSite(function (h) { return h === route.host; }, route.page, xmlFromTab(route.url, doi), true);
      }
      if (route.kind === "mdpi") {
        return getText("https://doi.org/" + doi).then(function (r) {
          var u = S.mdpiXmlUrl(r.url, r.text);
          if (!u) return fail("Could not tell MDPI's XML file from the article page (" + r.url + ").");
          return getText(u).then(function (x) {
            return x.status === 200 ? checked(x.text, doi, "publisher") : fail("MDPI answered " + x.status + " for " + u + ".");
          });
        });
      }
      // the XML links the publisher gave Crossref (eLife, Hindawi, and others)
      return crossrefLinks(doi).then(function (links) {
        var urls = links.filter(function (l) { return /xml/i.test(l["content-type"] || ""); })
          .map(function (l) { return l.URL; })
          .filter(function (u, i, a) { return a.indexOf(u) === i; });
        if (!urls.length) return fail(S.publisherName(doi) + " gives no XML of this article that the extension knows of (none in its Crossref record).");
        var last = null;
        return urls.reduce(function (p, u) {
          return p.then(function (done) {
            if (done && done.ok) return done;
            return getText(u).then(function (r) {
              if (r.status === 200) return checked(r.text, doi, "publisher");
              if (r.status === 403) {   // refuses a plain request: try from a tab on its site (Hindawi)
                var h = hostOf(u);
                return onSite(function (x) { return x === h; }, "https://" + h + "/", xmlFromTab(u, doi), true);
              }
              return fail("The publisher answered " + r.status + " for " + u + ".");
            }).then(function (res) { last = res; return res; });
          });
        }, Promise.resolve(null)).then(function (res) { return res || last; });
      });
    });
  }

  // ---- PubMed Central's XML ---------------------------------------------------------
  function pmcXml(doi) {
    return pmcid(doi).then(function (id) {
      if (!id) return fail("This article is not in PubMed Central.");
      var u = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/efetch.fcgi?db=pmc&tool=" + TOOL + "&id=" + id.replace(/^PMC/, "");
      return getText(u).then(function (r) {
        if (r.status !== 200) return fail("NCBI answered " + r.status + ".");
        var a = S.extractArticle(r.text);
        if (!a) return fail("NCBI gave no article for " + id + ".");
        var res = S.checkXml(a, doi);
        if (res === "no_text") return fail("PubMed Central has only the front matter of " + id + ": the article is not in its open-access subset.");
        if (res !== "ok") return fail("Not saved: " + S.REASONS[res] + ".");
        return saveXml(a, doi, "pmc").then(function (o) { o.msg += " (" + id + ")"; return o; });
      });
    });
  }

  // ---- the PDF ----------------------------------------------------------------------
  function savePdfBlob(blob, doi, from) {
    var name = S.fileName(doi, "article", "pdf");
    return save(blob, name, "application/pdf").then(function () { return ok("Saved " + name + " (" + from + ")"); });
  }
  // work() for onSite: read the PDF at url from the tab
  function pdfFromTab(url, doi, from) {
    return function (tabId) {
      return inTab(tabId, pageFetch, [url, true]).then(function (r) {
        if (!r || !r.dataUrl) return fail(from + ": no answer" + (r && r.error ? " (" + r.error + ")" : "") + ".", true);
        return fetch(r.dataUrl).then(function (x) { return x.blob(); }).then(function (b) {
          return isPdf(b).then(function (yes) {
            return yes ? savePdfBlob(b, doi, from) : fail(from + ": the answer was not a PDF (" + (r.type || "unknown type") + ", status " + r.status + ").", true);
          });
        });
      });
    };
  }

  function pdf(doi) {
    var tried = [], p = S.prefix(doi);
    function attempt(fn) {
      return function (done) {
        if (done && done.ok) return done;
        return fn().then(function (res) { if (res && !res.ok) tried.push(res.msg); return res; });
      };
    }
    return keys().then(function (K) {
      var chain = Promise.resolve(null);
      // 1. Wiley's text-mining service, with the token
      if (S.WILEY.indexOf(p) >= 0) {
        chain = chain.then(attempt(function () {
          if (!K.wiley_tdm) return Promise.resolve(fail("No Wiley token: run make_keys.ps1 (it reads WILEY_TDM_TOKEN)."));
          return getBlob("https://api.wiley.com/onlinelibrary/tdm/v1/articles/" + encodeURIComponent(doi),
                         { headers: { "Wiley-TDM-Client-Token": K.wiley_tdm } }).then(function (r) {
            return isPdf(r.blob).then(function (yes) {
              return yes ? savePdfBlob(r.blob, doi, "Wiley's text-mining service")
                         : fail("Wiley's text-mining service answered " + r.status + " without a PDF.");
            });
          });
        }));
      }
      // 2. the PDF link the open page names, when the page is this article's
      if (samePage(doi) && state.page.pdf) {
        var link = state.page.pdf;
        chain = chain.then(attempt(function () {
          return pdfFromTab(link, doi, "the page's PDF link")(state.tab.id).then(function (res) {
            if (res.ok) return res;
            // the page could not read it (another site): let the browser download it with its cookies
            return browserDownload(link, S.fileName(doi, "article", "pdf")).then(function (it) {
              if (it && it.state === "complete" && /pdf/i.test(it.mime || "")) return ok("Saved " + it.filename + " (the page's PDF link)");
              if (it && it.state === "complete") return fail("The page's PDF link gave " + (it.mime || "a file of unknown type") + ", not a PDF; it was saved as " + it.filename + ".");
              return fail("The page's PDF link could not be downloaded" + (it && it.error ? " (" + it.error + ")" : "") + ".");
            });
          });
        }));
      }
      // 3. the open-access PDF locations Unpaywall knows of (it asks for an email address)
      chain = chain.then(function (done) {
        if (done && done.ok) return done;
        if (!K.unpaywall_email) { tried.push("No email address for Unpaywall: run make_keys.ps1 (it reads UNPAYWALL_EMAIL)."); return done; }
        return getText("https://api.unpaywall.org/v2/" + encodeURIComponent(doi) + "?email=" + encodeURIComponent(K.unpaywall_email)).then(function (r) {
          var locs = [];
          try {
            var j = JSON.parse(r.text);
            [j.best_oa_location].concat(j.oa_locations || []).forEach(function (l) {
              if (l && l.url_for_pdf && locs.indexOf(l.url_for_pdf) < 0) locs.push(l.url_for_pdf);
            });
          } catch (e) { /* no answer: nothing to try */ }
          if (!locs.length) { tried.push("Unpaywall knows no open-access PDF" + (r.status === 200 ? "" : " (it answered " + r.status + ")") + "."); return done; }
          return locs.slice(0, 3).reduce(function (c, u) {
            return c.then(attempt(function () {
              return getBlob(u).then(function (b) {
                return isPdf(b.blob).then(function (yes) {
                  if (yes) return savePdfBlob(b.blob, doi, "Unpaywall: " + hostOf(u));
                  var h = hostOf(u);   // refused (Cloudflare and the like): from a tab on its site
                  return onSite(function (x) { return x === h; }, "https://" + h + "/", pdfFromTab(u, doi, "Unpaywall: " + h), true);
                });
              });
            }));
          }, Promise.resolve(done));
        });
      });
      // 4. Springer, Nature, BMC: their PDF address, from a tab on link.springer.com
      if (S.SPRINGER.indexOf(p) >= 0) {
        chain = chain.then(attempt(function () {
          var u = "https://link.springer.com/content/pdf/" + doi + ".pdf";
          return onSite(function (h) { return h === "link.springer.com"; }, "https://link.springer.com/article/" + doi,
                        pdfFromTab(u, doi, "Springer's PDF address"), true);
        }));
      }
      // 5. the PDF links in the publisher's Crossref record
      chain = chain.then(function (done) {
        if (done && done.ok) return done;
        return crossrefLinks(doi).then(function (links) {
          var urls = links.filter(function (l) { return /pdf/i.test(l["content-type"] || "") || /\.pdf($|\?)/i.test(l.URL); })
            .map(function (l) { return l.URL; })
            .filter(function (u, i, a) { return a.indexOf(u) === i && !/api\.wiley\.com/.test(u); });
          return urls.reduce(function (c, u) {
            return c.then(attempt(function () {
              return getBlob(u).then(function (r) {
                return isPdf(r.blob).then(function (yes) {
                  if (yes) return savePdfBlob(r.blob, doi, "the PDF link in Crossref");
                  var h = hostOf(u);   // refused (Cloudflare and the like): from a tab on its site
                  return onSite(function (x) { return x === h; }, "https://" + h + "/", pdfFromTab(u, doi, "the PDF link in Crossref"), true);
                });
              });
            }));
          }, Promise.resolve(done));
        });
      });
      // 6. Europe PMC's copy of an open-access article in PubMed Central (it
      //    refuses plain requests, 403: from a tab on europepmc.org)
      chain = chain.then(attempt(function () {
        return pmcid(doi).then(function (id) {
          if (!id) return fail("Not in PubMed Central.");
          return onSite(function (h) { return h === "europepmc.org"; }, "https://europepmc.org/article/PMC/" + id,
                        pdfFromTab("https://europepmc.org/articles/" + id + "?pdf=render", doi, "Europe PMC, " + id), true);
        });
      }));
      return chain.then(function (res) {
        if (res && res.ok) return res;
        return fail("No PDF found. Tried: " + (tried.length ? tried.join(" | ") : "nothing applied to this DOI") + "");
      });
    });
  }

  // ---- the menu ---------------------------------------------------------------------
  function currentDoi() { return S.cleanDoi($("doi").value); }
  function samePage(doi) { return !!state.page.doi && state.page.doi.toLowerCase() === doi.toLowerCase(); }
  function run(button, label, fn) {
    $(button).addEventListener("click", function () {
      var doi = currentDoi();
      if (!doi) { log("Give a DOI first (10.xxxx/...).", "fail"); return; }
      var buttons = document.querySelectorAll("button");
      buttons.forEach(function (b) { b.disabled = true; });
      var li = log(label + " " + doi + ": working…");
      Promise.resolve().then(function () { return fn(doi); })
        .catch(function (e) { return fail("Error: " + (e && e.message ? e.message : e)); })
        .then(function (res) {
          li.textContent = label + " " + doi + ": " + res.msg;
          li.className = res.ok ? "ok" : "fail";
          buttons.forEach(function (b) { b.disabled = false; });
        });
    });
  }
  run("publisher", "Publisher's XML,", publisherXml);
  run("pmc", "PubMed Central's XML,", pmcXml);
  run("pdf", "PDF,", pdf);

  // popup.html?tab=<id> works on that tab instead of the open one (for tests,
  // which open this page in a tab of its own)
  var asked = parseInt(new URLSearchParams(location.search).get("tab"), 10);
  (asked ? chrome.tabs.get(asked).then(function (t) { return [t]; })
         : chrome.tabs.query({ active: true, currentWindow: true })).then(function (tabs) {
    state.tab = tabs[0] || null;
    if (!state.tab) return;
    return inTab(state.tab.id, pageInfo).then(function (info) {
      info = info || {};
      var doi = null, from = "";
      (info.meta || []).some(function (m) { doi = S.cleanDoi(m); return !!doi; });
      if (doi) from = "page";
      if (!doi && (doi = S.cleanDoi(state.tab.url))) from = "address";
      return (doi ? Promise.resolve(doi) : sciencedirectDoi(state.tab.url)).then(function (d) {
        if (!doi && d) { doi = d; from = "pii"; }
        if (!doi && (doi = S.cleanDoi(info.link))) from = "link";
        state.page = { doi: doi, pdf: info.pdf || null };
        if (doi) $("doi").value = doi;
        if (from === "pii") $("note").textContent = "Looked up from the ScienceDirect article number in the address.";
        if (from === "link") $("note").textContent = "Taken from the first DOI link on the page: check that it is this article's.";
        if (!doi) $("note").textContent = "No DOI found on this page: type one.";
      });
    });
  });
  $("doi").addEventListener("keydown", function (e) { if (e.key === "Enter") $("publisher").click(); });
})();
