# Metacheck reports and downloads: browser extension

Two things:

1. **On a preprint's page**, a button in the bottom right corner that opens Metacheck's report on that preprint, when the server's Metacheck site has one. Without a report, nothing is shown.
2. **Under the extension's icon**, a menu that downloads the open article's XML (the publisher's own, and PubMed Central's, as separate files) and its PDF.

## The report button

| Server | Pages | Site |
|---|---|---|
| PsyArXiv | `www.psyarxiv.org/preprint/<id>/v<version>` (where `osf.io/preprints/psyarxiv/<id>` now leads), `www.psyarxiv.org/preprints/<id>`, `osf.io/preprints/psyarxiv/<id>` | lakens.github.io/psyarxiv_metacheck |
| MetaArXiv | `osf.io/preprints/metaarxiv/<id>` | lakens.github.io/metaarxiv_metacheck |
| SocArXiv | `osf.io/preprints/socarxiv/<id>` | lakens.github.io/socarxiv_metacheck |
| EdArXiv | `osf.io/preprints/edarxiv/<id>` | lakens.github.io/edarxiv_metacheck |
| medRxiv | `www.medrxiv.org/content/<DOI prefix>/<id>v<version>` | lakens.github.io/medrxiv_metacheck |
| EcoEvoRxiv | `ecoevorxiv.org/repository/view/<id>/` | lakens.github.io/ecoevorxiv_metacheck |
| SportRxiv | `sportrxiv.org/index.php/server/preprint/view/<id>` | lakens.github.io/sportrxiv_metacheck |

- OSF's short links `osf.io/<id>` do not say the server: the four OSF lists are searched, in the order of the table.
- The id with or without its version ending (`jc6rp_v1` or `jc6rp`). EcoEvoRxiv and SportRxiv have no version in the address. When the address has no version, or only another version was checked, the button opens the newest version checked and says which ("Metacheck report (version 2)").
- Green as the sites' links; grey when none of the Metacheck modules applied to the preprint. The × hides it on that page.
- It reads the site's `data/index.json` once per page.

## The downloads menu

Click the extension's icon. The menu shows the DOI it found on the page (from the page's `citation_doi` and similar tags, else the address, else on ScienceDirect the article number in the address looked up through Elsevier's API, else the first doi.org link on the page; it can be changed), and three buttons. Each saves one file to the Downloads folder, named after the DOI (`10.1002_ejsp.2023_publisher.xml`, `..._pmc.xml`, `..._article.pdf`), or says why it could not. Keep the menu open until the result is shown: closing it stops the download.

The sources are those of `fetch_versions.R` and `fetch_browser_list.R` in [scienceverse/papers](https://github.com/scienceverse/papers) (see `downloading_articles.md` there), and a file is saved only when it passes the same check: it is an article's XML, it contains the article's DOI, and it has body text.

**The publisher's XML**, by DOI prefix:

| Publisher | How |
|---|---|
| Elsevier (10.1016) | Elsevier's article API, with the key; on the TU/e network or its VPN |
| Springer, Nature, BMC | Springer Nature's Open Access API, with the key; open-access articles only, about 500 requests a day |
| PLOS (10.1371) | PLOS's XML address |
| Frontiers (10.3389) | The article page's address followed by `/xml/nlm` |
| Wiley, SAGE, Taylor & Francis, Royal Society, AHA, Science, PNAS | `<host>/doi/full-xml/<DOI>`, read from a tab on the publisher's site (these are behind Cloudflare, which refuses requests that do not come from a browser page) |
| MDPI (10.3390) | The XML file on mdpi-res.com, whose address follows from the article page (its journal code, volume and article number); MDPI's own `.../xml` page is behind Cloudflare's Turnstile check |
| Others (eLife, Hindawi, ...) | The XML links the publisher gave Crossref; one that refuses a plain request is read from a tab on its site |

When the open tab is on the publisher's site, the extension reads from it; otherwise it opens the article in a background tab and closes it afterwards.

**PubMed Central's XML**: NCBI's id converter for the PMC id, then NCBI's E-utilities. Saved only when it has body text (for articles outside PMC's open-access subset, PMC gives only the front matter).

**The PDF**, the first that works of:
1. Wiley's text-mining service, with the token (Wiley articles).
2. The PDF link the open page names (`citation_pdf_url`), when the page is this article's; read from the page, or downloaded by the browser itself when the page cannot read it.
3. The open-access PDF locations Unpaywall knows of (up to three), read from a tab on their site when a plain request is refused.
4. Springer's PDF address, from a tab on link.springer.com (Springer, Nature, BMC).
5. The PDF links in the article's Crossref record.
6. Europe PMC's PDF of an article in PubMed Central, from a tab on europepmc.org.

Elsevier's API is not used for PDFs: it sends only the first page.

### Keys

The keys are read from `keys.json` in this folder, which `make_keys.ps1` writes from the Windows environment or the `.Renviron` files:

| In keys.json | Variable | For |
|---|---|---|
| `elsevier` | `ELSEVIER_API_KEY` | Elsevier's XML |
| `springer_oa` | `SPRINGER_OA_API_KEY` | Springer Nature's XML |
| `wiley_tdm` | `WILEY_TDM_TOKEN` | Wiley's PDFs |
| `unpaywall_email` | `UNPAYWALL_EMAIL` | Unpaywall, which asks for an email address with each request |

```
powershell -ExecutionPolicy Bypass -File extension\make_keys.ps1
```

then reload the extension. `keys.json` is in the repository's `.gitignore`, so git never takes it in. The other sources need no key.

## Installing it yourself, without a store

Vivaldi, Chrome, Edge, Brave, Opera:
1. Open `vivaldi://extensions` (Chrome: `chrome://extensions`, Edge: `edge://extensions`).
2. Switch on "Developer mode".
3. Choose "Load unpacked" and select this `extension` folder.
After a change to the files, press the reload arrow on the extension's card. Chrome-based browsers mention the Firefox setting in `manifest.json` (`browser_specific_settings`) as an unrecognised key; that is harmless.

Firefox: open `about:debugging#/runtime/this-firefox`, choose "Load Temporary Add-on…", and select `manifest.json`. Firefox removes it again when it closes; a lasting installation needs the extension signed through addons.mozilla.org. Firefox asks separately for permission to read all sites, which the downloads need.

## Permissions

`downloads` (to save the files), `scripting` and all sites (to read the DOI from the open page, and to read XML and PDFs from a tab on a publisher's site). The report button runs only on the preprint servers' pages above.

## Publishing it

The downloads menu is for personal use: it needs keys, and reading from publishers' sites in a tab may not fit every publisher's text-mining terms. A version for a store would leave out `popup.html`, `popup.js`, `sources.js`, `make_keys.ps1` and `keys.json`, and the `action`, `permissions` and `host_permissions` entries of `manifest.json`.

- Chrome Web Store (also installs in Vivaldi, Edge, Brave, Opera): a one-time developer registration fee; each version is reviewed. Upload a .zip of the contents of this folder (`manifest.json` at the top of the .zip).
- Firefox Add-ons (addons.mozilla.org): free; each version is reviewed. Same .zip. The id in `manifest.json` (`metacheck-psyarxiv@lakens.github.io`) identifies it there.
- Raise `version` in `manifest.json` for every new upload.

## Testing the code

`content.js` and `sources.js` also run under Node for their address, DOI and lookup functions, without a page:

```
node -e "const x = require('./extension/content.js'); console.log(x.preprintId('https://www.medrxiv.org/content/10.64898/2026.02.25.26344759v3'))"
node -e "const s = require('./extension/sources.js'); console.log(s.publisherRoute('10.1111/abc.1'))"
```
