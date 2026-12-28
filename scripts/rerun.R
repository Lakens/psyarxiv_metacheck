# Runs checks of preprints checked before on this computer, in parts: only the
# checks asked for run, the others are taken from the stored result. Writes,
# when asked, the report page (from the stored and the new results together)
# and the RO-Crate of the paper's files (from the results of the repository
# checks that ran). Called by rerun.py, once per batch of preprints, in one R
# session. Builds on add_checks.R (sourced: its helpers).
#
#   Rscript scripts/rerun.R <jobs.json> [<metacheck folder>]
#
# jobs.json is a list of jobs; each has
#   result   the stored result (JSON, unpacked): its `paper` is the paper as
#            converted, its `modules` the results of the checks made before
#   checks   the checks to run now (any but reproducibility_check, which runs
#            the paper's code and is done by the SURF server, see rerun.py).
#            The repository checks form a chain (repo_check, code_check,
#            data_check, codebook_check, scale_check); a check in it needs the
#            results of those before it, so they run as well; only the results
#            of the checks asked for are written.
#   zip      the files.zip of an earlier check (files on pCloud), or null:
#            the checks use its files and download only what is not in it
#   out      what is written (JSON): `metacheck_version`, `modules` (the
#            results of the asked checks, as the server stores them), `ran`,
#            `order` (the page's order), `files_used`, `repro_probe` (see
#            below), and `report_html` when `page` is true
#   page     true: build the report page, from the stored results with the
#            new ones in their place; "unless_code": only when the probe
#            (below) finds no code to run. With `checks` empty only the page is
#            built (for example after the server ran the reproducibility
#            check: `result` then holds every result already)
#   crate    a folder: write the RO-Crate there (ro-crate-metadata.json,
#            openscales/, parts.rds), from the chain's results; needs the
#            chain to have run (repo_check in `checks`)
#   keep     a folder: the files the checks downloaded that were not in `zip`
#            are moved there (as <repository>/<path>), for a new files.zip
#   probe    true: after the chain, reproducibility_check runs without
#            running any code (execute = FALSE), to learn whether the paper
#            has code the server should run: `repro_probe` is its traffic
#            light and its stored form (used as the result when it is "na":
#            nothing to run)
#   name     the crate's name (the preprint's id)
#
# A job that fails writes its reason to <out>.error and the next one goes on.
# No language model is used, as the server uses none for these checks.

args0 <- commandArgs(FALSE)
here <- dirname(normalizePath(sub("^--file=", "", grep("^--file=", args0, value = TRUE)[1])))
source(file.path(here, "add_checks.R"), local = FALSE)   # helpers; its main part does not run

# the server's order (update.py MODULES, then worker.R .run_paper_code(): the
# chain after the other checks)
# lasting caches, above all the repositories' listings (rerun.py --cache-dir);
# empty: none
CACHE_DIR <- Sys.getenv("RERUN_CACHE_DIR")
SERVER_ORDER <- c("power", "marginal", "prereg_check", "ref_pubpeer", "ref_retraction",
                  "ref_replication", "stat_check", "stat_p_exact", "stat_p_nonsig",
                  "stat_effect_size", "ethics_check", CHAIN, "reproducibility_check")

# what the server keeps of a check's result (worker.R, do_job()), with the
# fields of reproducibility_check and repo_check's repo_metadata
stored_form <- function(r) json_safe(c(
  list(module = r$module, title = r$title, traffic_light = r$traffic_light,
       summary_text = r$summary_text, table = r$table, summary_table = r$summary_table,
       section = r$section, report = r$report),
  Filter(Negate(is.null), list(
    checks = r$checks, checklist_section = r$checklist_section, intro = r$intro,
    naming_issues = r$naming_issues, useless_files = r$useless_files,
    findings = r$findings, careless = r$careless,
    ownership = r$ownership, table_not_checked = r$table_not_checked,
    repo_metadata = r$repo_metadata,
    version_pin = r$version_pin, per_paper = r$per_paper,
    run_results = if (!is.null(r$run_results) && exists("run_results_kept")) run_results_kept(r$run_results),
    modifications = r$modifications, artifacts = r$artifacts, environment = r$environment))))

order_like_server <- function(x) c(intersect(SERVER_ORDER, x), setdiff(x, SERVER_ORDER))

n_files <- function(dir) if (dir.exists(dir)) length(list.files(dir, recursive = TRUE, all.files = TRUE)) else 0L

rerun_one <- function(job) {
  asked <- unlist(job$checks) %||% character(0)
  if ("reproducibility_check" %in% asked) stop("reproducibility_check is run by the SURF server", call. = FALSE)
  unknown <- setdiff(asked, metacheck::module_list()$name)
  if (length(unknown)) stop("metacheck ", as.character(utils::packageVersion("metacheck")),
                            " has no check named ", paste(unknown, collapse = ", "), call. = FALSE)
  txt <- read_text(job$result)
  raw <- jsonlite::fromJSON(txt, simplifyVector = FALSE)
  if (!is.list(raw$paper) || !length(raw$paper)) stop("the result does not hold the paper as converted", call. = FALSE)
  paper_file <- tempfile(fileext = ".json")
  on.exit(unlink(paper_file), add = TRUE)
  writeLines(jsonlite::toJSON(raw$paper, auto_unbox = TRUE, null = "null", digits = NA), paper_file, useBytes = TRUE)
  paper <- metacheck::read(paper_file)
  if (!length(paper$paper_id) || !NROW(paper$text)) stop("the stored paper could not be read", call. = FALSE)
  if (!length(paper$info$title) || is.na(paper$info$title[1]) || !nzchar(trimws(paper$info$title[1])))
    paper$info$title <- "(no title found in the file)"
  stored <- from_json(txt)$modules %||% list()
  rm(raw, txt)

  out <- list(metacheck_version = as.character(utils::packageVersion("metacheck")),
              modules = setNames(list(), character(0)), ran = I(character(0)), files_used = 0L)
  full <- list()
  if (length(asked)) {
    session <- tempfile("metacheck-repo-files")
    cache <- tempfile("metacheck-cache")
    on.exit(unlink(c(session, cache), recursive = TRUE), add = TRUE)
    options(metacheck.repo_cache.dir = cache)
    out$files_used <- use_downloaded(job$zip, session)
    before <- n_files(session)

    run <- order_like_server(checks_to_run(asked))
    want_crate <- !is.null(job$crate) && "repo_check" %in% run
    probe <- isTRUE(job$probe) && "code_check" %in% run
    fetch <- list(max_file_size = MAX_FILE_MB, max_download_size = MAX_DOWNLOAD_MB)
    margs <- list(code_check = fetch, data_check = fetch)
    if (want_crate && !"codebook_check" %in% run) run <- order_like_server(c(run, "codebook_check"))
    if (any(c("scale_check", "codebook_check") %in% run) && (want_crate || "scale_check" %in% run)) {
      # as the server: the scales are found when the crate or scale_check needs them
      margs$codebook_check <- list(extract_scales = TRUE, scale_report = FALSE)
    }
    if (probe) {
      run <- c(run, "reproducibility_check")
      margs$reproducibility_check <- c(list(execute = FALSE, local_only = FALSE), fetch)
    }
    # metacheck's lasting caches (cache = TRUE) in one folder that outlives the
    # run (RERUN_CACHE_DIR; rerun.py --cache-dir): above all the repositories'
    # listings (.metacheck_repo_info_cache), so a later rerun does not ask OSF
    # and the others again what a repository holds. cache = TRUE also keeps
    # downloaded files: those go to this preprint's folder (session, where its
    # earlier files.zip was unpacked, same layout), so they still end up in its
    # files.zip and nowhere else. A listing is not refreshed by itself:
    # metacheck::repo_info_cache_clear(), or delete the folder, for new ones.
    if (nzchar(CACHE_DIR)) {
      options(metacheck.cache.dir = CACHE_DIR, metacheck.repo_info_cache.dir = NULL,
              metacheck.repo_cache.dir = session)
      for (m in intersect(c("repo_check", "code_check", "data_check", "reproducibility_check"), run))
        margs[[m]] <- c(margs[[m]], list(cache = TRUE))
    }
    metacheck::llm_use(FALSE)
    full <- metacheck::report_module_run(paper, run, margs)
    names(full) <- vapply(full, function(r) r$module %||% "", character(1))
    missing <- setdiff(asked, names(full))
    if (length(missing)) stop("no result for ", paste(missing, collapse = ", "), call. = FALSE)
    out$ran <- I(run)
    out$modules <- lapply(full[asked], stored_form)
    if (probe) {
      rp <- full[["reproducibility_check"]]
      out$repro_probe <- list(traffic_light = rp$traffic_light, result = stored_form(rp))
      # nothing to run: this is the check's result, and the page can be built now
      if (identical(job$page, "unless_code") && identical(rp$traffic_light, "na")) {
        out$modules$reproducibility_check <- out$repro_probe$result
        job$page <- TRUE
      }
    }
    if (want_crate) {
      dir.create(job$crate, recursive = TRUE, showWarnings = FALSE)
      listed <- full[["repo_check"]]$table
      out$crate <- tryCatch({
        if (!is.data.frame(listed) || !nrow(listed)) list(status = "none") else {
          # with the experimental tasks in the trial-level files, as the
          # server's crates (surf-research-cloud api/worker.R; metacheck
          # 0.6.1.2 and later): without tasks = TRUE the crate had none
          meta_args <- list(session, job$crate, paper = paper, results = full,
                            name = job$name, parts = file.path(job$crate, "parts.rds"), quiet = TRUE)
          if ("tasks" %in% names(formals(metacheck::repo_file_metadata))) meta_args$tasks <- TRUE
          crate <- do.call(metacheck::repo_file_metadata, meta_args)
          graph <- jsonlite::read_json(crate)[["@graph"]]
          described <- sum(vapply(graph, function(e) "File" %in% unlist(e[["@type"]]) &&
                                    !startsWith(as.character(e[["@id"]] %||% ""), "openscales/") &&
                                    !isFALSE(e[["metacheck:downloaded"]]), logical(1)))
          list(status = "kept", files = described, files_listed = nrow(listed),
               scales = length(full[["codebook_check"]]$scales_osd),
               tasks = sum(vapply(graph, function(e) "metacheck:Task" %in% unlist(e[["@type"]]), logical(1))))
        }
      }, error = function(e) list(status = "failed", error = conditionMessage(e)))
    }
    # the files downloaded now (not from the earlier files.zip), for a new files.zip
    if (!is.null(job$keep) && n_files(session) > before) {
      dir.create(job$keep, recursive = TRUE, showWarnings = FALSE)
      for (r in list.files(session, full.names = TRUE)) file.copy(r, job$keep, recursive = TRUE)
      out$kept_new <- n_files(job$keep)
    }
  }

  if (isTRUE(job$page)) {
    new <- if (length(out$modules)) from_json(as_json(out$modules)) else list()
    all <- stored
    all[names(new)] <- new
    order <- order_like_server(names(all))
    out$order <- I(order)
    # a table with no rows is stored as [] and read back as an empty list, which
    # metacheck's file tree cannot take (nrow(list()) is NULL; vbkfg_v1, 15
    # December 2026, scienceverse/metacheck issue): no rows, no table
    all <- lapply(all, function(m) {
      if (!is.list(m)) return(m)
      for (f in c("naming_issues", "useless_files"))
        if (is.list(m[[f]]) && !is.data.frame(m[[f]]) && !length(m[[f]])) m[f] <- list(NULL)
      m
    })
    html <- render_page(all[order], paper)
    if (!nzchar(html)) stop("the report page is empty", call. = FALSE)
    out$report_html <- html
  }
  writeLines(as_json(out), job$out, useBytes = TRUE)
  # written whole: rerun.py reads it once this marker is there
  file.create(paste0(job$out, ".done"))
  invisible(TRUE)
}

rerun_batch <- function(jobs_path) {
  jobs <- jsonlite::fromJSON(read_text(jobs_path), simplifyVector = FALSE)
  for (j in jobs) {
    t0 <- Sys.time()
    ok <- tryCatch(rerun_one(j), error = function(e) {
      writeLines(conditionMessage(e), paste0(j$out, ".error"), useBytes = TRUE)
      FALSE
    })
    cat(sprintf("%s %s %.0fs\n", basename(j$out), if (isTRUE(ok)) "ok" else "failed",
                as.numeric(difftime(Sys.time(), t0, units = "secs"))))
    gc(verbose = FALSE)
  }
}

if (sys.nframe() == 0) {
  a <- commandArgs(TRUE)
  if (!length(a)) stop("usage: rerun.R <jobs.json> [<metacheck folder>]")
  if (length(a) >= 2 && nzchar(a[2])) {
    suppressMessages(devtools::load_all(a[2], quiet = TRUE))
  } else {
    suppressMessages(library(metacheck))
  }
  source(system.file("plumber", "utils", "helpers.R", package = "metacheck"), local = FALSE)
  # A language model for the power check, stat_p_nonsig and ethics_check
  # only, as on the server (its
  # app/llm_modules.R: metacheck has one switch, llm_use(), so it is set at
  # the start of every check): RERUN_LLM_MODEL, e.g. ollama/gpt-oss:120b-capped
  # on the SURF GPU workspace through an SSH tunnel (OLLAMA_BASE_URL).
  model <- Sys.getenv("RERUN_LLM_MODEL")
  if (nzchar(model)) {
    metacheck::llm_model(model)
    metacheck::llm_max_calls(5000L)
    # as on the server since 28 December 2026: also stat_p_nonsig and ethics_check
    hook <- quote(metacheck::llm_use(isTRUE(module %in% c("power", "stat_p_nonsig", "ethics_check"))))
    places <- list(asNamespace("metacheck"))
    if ("package:metacheck" %in% search()) places <- c(places, list(as.environment("package:metacheck")))
    for (where in places) suppressMessages(trace("module_run", tracer = hook, where = where, print = FALSE))
  }
  rerun_batch(a[1])
}
