// Where an article's XML and PDF can be had, and whether a downloaded file is
// the article. The same sources and checks as fetch_versions.R and
// fetch_browser_list.R in github.com/scienceverse/papers (see
// downloading_articles.md there). Used by popup.js; runs under node for the tests.
(function (root) {
  "use strict";

  var SPRINGER = ["10.1007", "10.1038", "10.1186", "10.3758", "10.1057", "10.1140", "10.1245"];
  var WILEY = ["10.1002", "10.1111", "10.1113"];
  // publishers on Atypon's platform serve <host>/doi/full-xml/<DOI>, behind Cloudflare: a real browser only
  var ATYPON = {
    "10.1002": "onlinelibrary.wiley.com", "10.1111": "onlinelibrary.wiley.com",
    "10.1113": "physoc.onlinelibrary.wiley.com",
    "10.1177": "journals.sagepub.com", "10.1080": "www.tandfonline.com",
    "10.1098": "royalsocietypublishing.org", "10.1161": "www.ahajournals.org",
    "10.1126": "www.science.org", "10.1073": "www.pnas.org"
  };
  var PLOS = {
    pone: "plosone", pbio: "plosbiology", pmed: "plosmedicine", pcbi: "ploscompbiol", pgen: "plosgenetics",
    ppat: "plospathogens", pntd: "plosntds", pdig: "digitalhealth", pclm: "climate", pgph: "globalpublichealth",
    pwat: "water", pmen: "mentalhealth", pcsy: "complexsystems", pstr: "sustainabilitytransformation"
  };
  var NAMES = {
    "10.1016": "Elsevier", "10.1371": "PLOS", "10.3389": "Frontiers", "10.3390": "MDPI", "10.7554": "eLife",
    "10.1002": "Wiley", "10.1111": "Wiley", "10.1113": "Wiley (The Journal of Physiology)", "10.1177": "SAGE",
    "10.1080": "Taylor & Francis", "10.1098": "the Royal Society", "10.1161": "the American Heart Association",
    "10.1126": "Science", "10.1073": "PNAS"
  };

  // A DOI out of a meta tag's content, a link or an address: "10.1002/ejsp.2023", or null.
  function cleanDoi(s) {
    if (!s) return null;
    s = String(s).trim();
    try { s = decodeURIComponent(s); } catch (e) { /* keep it as it is */ }
    var m = s.match(/10\.\d{4,9}\/[^\s"'<>#?]+/);
    if (!m) return null;
    var d = m[0].replace(/[.,;:)\]]+$/, "");
    // article pages on Atypon's platform add a part after the DOI: /doi/full/10.1002/x.1/abstract
    d = d.replace(/\/(abstract|full|fulltext|pdf|epdf|references|figures|suppl)$/i, "");
    return d;
  }
  function prefix(doi) { return doi.split("/")[0]; }
  function publisherName(doi) {
    var p = prefix(doi);
    if (NAMES[p]) return NAMES[p];
    if (SPRINGER.indexOf(p) >= 0) return "Springer Nature";
    return "the publisher";
  }

  // How to get the publisher's own XML of a DOI. One of:
  //   {kind: "elsevier", url}           Elsevier's article API, with the key
  //   {kind: "springer", url}           Springer Nature's Open Access API, with the key (open-access articles only)
  //   {kind: "plain", url}              a plain request (PLOS)
  //   {kind: "frontiers"}               follow doi.org to the article page, then <page>/xml/nlm
  //   {kind: "browser", host, url, page}  the XML at url, read from a tab on host (opened at page when needed)
  //   {kind: "mdpi"}                    follow doi.org to the article page, then its file on mdpi-res.com
  //   {kind: "crossref"}                the XML links the publisher gave Crossref
  function publisherRoute(doi) {
    var p = prefix(doi);
    if (p === "10.1016") return { kind: "elsevier", url: "https://api.elsevier.com/content/article/doi/" + doi };
    if (SPRINGER.indexOf(p) >= 0) return { kind: "springer", url: "https://api.springernature.com/openaccess/jats?q=doi:" + encodeURIComponent(doi) };
    if (p === "10.1371") {
      var j = doi.replace(/^10\.1371\//i, "").match(/^journal\.([a-z]+)\./i);
      if (j && PLOS[j[1].toLowerCase()]) {
        return { kind: "plain", url: "https://journals.plos.org/" + PLOS[j[1].toLowerCase()] + "/article/file?id=" + doi + "&type=manuscript" };
      }
      return { kind: "crossref" };
    }
    if (p === "10.3389") return { kind: "frontiers" };
    if (ATYPON[p]) {
      var h = ATYPON[p];
      return { kind: "browser", host: h, url: "https://" + h + "/doi/full-xml/" + doi, page: "https://" + h + "/doi/" + doi };
    }
    if (p === "10.3390") return { kind: "mdpi" };
    return { kind: "crossref" };
  }

  // Frontiers' XML from its article page's address, or null.
  function frontiersXmlUrl(pageUrl) {
    if (!/\/journals\/[^/]+\/articles\//.test(pageUrl || "")) return null;
    return pageUrl.replace(/[?#].*$/, "").replace(/\/(full|abstract)$/, "") + "/xml/nlm";
  }
  // MDPI's XML file, from its article page's address and text, or null. The
  // page's own .../xml address is a page behind Cloudflare's Turnstile check
  // (December 2026); the file it downloads lies on mdpi-res.com, which answers
  // a plain request, at <journal>/<journal>-<volume>-<article, 5 digits>/
  // article_deploy/<same>.xml, with <journal> the code in the page's link to
  // its journal (/journal/behavsci).
  function mdpiXmlUrl(pageUrl, html) {
    var p = (pageUrl || "").match(/^https:\/\/(?:www\.)?mdpi\.com\/[^/]+\/(\d+)\/\d+\/(\d+)/);
    var j = (html || "").match(/\/journal\/([a-z0-9]+)/i);
    if (!p || !j) return null;
    var code = j[1].toLowerCase(), f = code + "-" + p[1] + "-" + ("00000" + p[2]).slice(-Math.max(5, p[2].length));
    return "https://mdpi-res.com/" + code + "/" + f + "/article_deploy/" + f + ".xml";
  }

  // Is x (text) this DOI's article, with text? "ok" or the reason it is not
  // (as check_xml in fetch_versions.R).
  function checkXml(x, doi) {
    x = x || "";
    if (!/<(article|component|full-text-retrieval-response)[\s>]/.test(x.slice(0, 20000))) return "not_article_xml";
    if (x.slice(0, 200000).toLowerCase().indexOf(String(doi).toLowerCase()) < 0) return "doi_not_in_file";
    if (!/<body[\s>]|<ce:sections[\s>]|<ce:para[\s>]/.test(x)) return "no_text";
    return "ok";
  }
  var REASONS = {
    not_article_xml: "the answer was not an article's XML",
    doi_not_in_file: "the XML is not this article's (its DOI is not in it)",
    no_text: "the XML has no body text (only the title, abstract and the like)"
  };

  // The <article> out of an answer that wraps it (Springer's <response>, PMC's
  // <pmc-articleset>), with the namespaces it uses declared on it (PMC declares
  // them only in its DTD). null when there is no <article>.
  function extractArticle(x) {
    var i = x.search(/<article[\s>]/), j = x.lastIndexOf("</article>");
    if (i < 0 || j < i) return null;
    var a = x.slice(i, j + "</article>".length);
    var open = a.slice(0, a.indexOf(">") + 1), add = "";
    var ns = { xlink: "http://www.w3.org/1999/xlink", mml: "http://www.w3.org/1998/Math/MathML", ali: "http://www.niso.org/schemas/ali/1.0/" };
    Object.keys(ns).forEach(function (k) {
      if (a.indexOf(k + ":") >= 0 && open.indexOf("xmlns:" + k + "=") < 0) add += " xmlns:" + k + "=\"" + ns[k] + "\"";
    });
    if (add) a = a.replace(/^<article/, "<article" + add);
    return a;
  }
  function withXmlHeader(x) {
    return /^<\?xml/.test(x) ? x : '<?xml version="1.0" encoding="UTF-8"?>\n' + x;
  }

  // The file name for a DOI's download: 10.1002_ejsp.2023_publisher.xml
  function fileName(doi, what, ext) {
    return String(doi).replace(/[\/\\:*?"<>|]+/g, "_") + "_" + what + "." + ext;
  }

  var api = {
    SPRINGER: SPRINGER, WILEY: WILEY, ATYPON: ATYPON, REASONS: REASONS,
    cleanDoi: cleanDoi, prefix: prefix, publisherName: publisherName, publisherRoute: publisherRoute,
    frontiersXmlUrl: frontiersXmlUrl, mdpiXmlUrl: mdpiXmlUrl, checkXml: checkXml,
    extractArticle: extractArticle, withXmlHeader: withXmlHeader, fileName: fileName
  };
  if (typeof module !== "undefined" && module.exports) module.exports = api;
  else root.MetacheckSources = api;
})(this);
