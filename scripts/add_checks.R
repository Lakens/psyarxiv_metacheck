# Adds checks to a preprint's stored result and builds its report page again,
# without running the other checks again: their results are taken from the
# stored result as they are (also the reproducibility check's, so no code of
# the paper is run). Called by add_checks.py, once per preprint.
#
#   Rscript scripts/add_checks.R <result.json> <checks> <files.zip or -> <out.json> [<metacheck folder>]
#   Rscript scripts/add_checks.R --batch <jobs.json> [<metacheck folder>]
#                (several preprints in one R session; see add_checks_batch())
#
#   result.json  the stored result (data/papers/<id>.json.gz, unpacked or not):
#                its `paper` is the paper as converted, its `modules` the
#                results of the checks made before
#   checks       the checks to run now, separated by commas (scale_check).
#                A check that is in the stored result already is run again and
#                its stored result replaced.
#   files.zip    the files an earlier check downloaded (files.zip on pCloud);
#                the checks use these and download only what is not in it.
#                "-": none, every file is downloaded from its repository.
#   out.json     what is written: `metacheck_version`, `modules` (the results
#                of the checks run now, in the form the server stores them),
#                `order` (the names of all checks, in the page's order),
#                `ran` (every check that ran, also those run only because a
#                later one needs their result) and `report_html` (the page,
#                built from the stored and the new results together)
#   metacheck folder  a folder with metacheck's code, loaded in place of the
#                installed metacheck (for development)
#
# The repository checks form a chain: repo_check, code_check, data_check,
# codebook_check, scale_check. A check in the chain needs the results of those
# before it, so they run as well (from the downloaded files, which takes
# seconds to minutes); their new results are not stored unless they were asked
# for. reproducibility_check is refused: it needs the server's sandbox.
#
# No language model is used, as the server uses none for these checks.

# (base R has %||% from 4.4.0; metacheck has its own)
if (!exists("%||%")) `%||%` <- function(a, b) if (is.null(a) || length(a) == 0) b else a

CHAIN <- c("repo_check", "code_check", "data_check", "codebook_check", "scale_check")
# as the server (worker.R, .run_paper_code(); the repository app's limits)
MAX_FILE_MB <- 100
MAX_DOWNLOAD_MB <- 500
MAX_ZIP_FILES <- 20000

read_text <- function(path) {
  con <- if (grepl("\\.gz$", path)) gzfile(path, "rt", encoding = "UTF-8") else file(path, "rt", encoding = "UTF-8")
  on.exit(close(con))
  paste(readLines(con, warn = FALSE), collapse = "\n")
}

# The checks to run for `asked`, in the server's order: the text checks first,
# then the chain up to the last check of it that was asked for.
checks_to_run <- function(asked) {
  in_chain <- intersect(CHAIN, asked)
  chain <- if (length(in_chain)) CHAIN[seq_len(max(match(in_chain, CHAIN)))] else character(0)
  c(setdiff(asked, CHAIN), chain)
}

# The files of an earlier check go into metacheck's session folder of
# downloads, which has the same layout (worker.R, .use_downloaded()). Returns
# the number of files, 0 when there is no usable .zip.
use_downloaded <- function(zip, session) {
  dir.create(session, recursive = TRUE, showWarnings = FALSE)
  options(metacheck.repo_cache.session_dir = session)
  if (is.null(zip) || !file.exists(zip)) return(0L)
  tryCatch({
    listing <- utils::unzip(zip, list = TRUE)
    files <- listing$Name[startsWith(listing$Name, "downloaded/") & !grepl("/$", listing$Name)]
    if (!length(files)) return(0L)
    if (length(files) > MAX_ZIP_FILES) stop(sprintf("%d files; at most %d are used", length(files), MAX_ZIP_FILES))
    if (any(grepl("(^|[/\\\\])\\.\\.([/\\\\]|$)", files) | grepl("^([/\\\\]|[A-Za-z]:)", files))) stop("unsafe file paths")
    stage <- tempfile("earlier_downloads")
    on.exit(unlink(stage, recursive = TRUE), add = TRUE)
    utils::unzip(zip, files = files, exdir = stage)
    for (r in list.files(file.path(stage, "downloaded"), full.names = TRUE)) {
      to <- file.path(session, basename(r))
      if (!file.exists(to) && !file.rename(r, to)) {
        # another drive: copied
        dir.create(to, showWarnings = FALSE)
        file.copy(list.files(r, full.names = TRUE, all.files = TRUE, no.. = TRUE), to, recursive = TRUE)
      }
    }
    length(files)
  }, error = function(e) {
    message("earlier downloaded files not used: ", conditionMessage(e))
    0L
  })
}

# What the server keeps of a check's result (worker.R, do_job()), except the
# fields only reproducibility_check gives.
stored_form <- function(r) json_safe(c(
  list(module = r$module, title = r$title, traffic_light = r$traffic_light,
       summary_text = r$summary_text, table = r$table, summary_table = r$summary_table,
       section = r$section, report = r$report),
  Filter(Negate(is.null), list(
    checks = r$checks, checklist_section = r$checklist_section, intro = r$intro,
    naming_issues = r$naming_issues, useless_files = r$useless_files,
    findings = r$findings, careless = r$careless,
    ownership = r$ownership, table_not_checked = r$table_not_checked,
    version_pin = r$version_pin, per_paper = r$per_paper))))

as_json <- function(x) jsonlite::toJSON(x, auto_unbox = TRUE, null = "null", na = "null", digits = NA,
                                        dataframe = "rows")
from_json <- function(txt) jsonlite::fromJSON(txt, simplifyVector = TRUE, simplifyDataFrame = TRUE,
                                              simplifyMatrix = FALSE)

# The names of all checks in the page's order: the stored order, each new
# check after the check before it in `ran` (the order they ran in) that is on
# the page, else at the end.
page_order <- function(stored, new, ran) {
  order <- stored
  for (m in setdiff(new, stored)) {
    before <- rev(intersect(ran[seq_len(match(m, ran) - 1)], order))
    at <- if (length(before)) match(before[1], order) else length(order)
    order <- append(order, m, after = at)
  }
  order
}

# The checklist report page, as the server builds it (worker.R,
# render_checklist_html()); stops when it cannot be built.
render_page <- function(module_output, paper) {
  prev <- metacheck::report_type()
  metacheck::report_type("checklist")
  on.exit(metacheck::report_type(prev), add = TRUE)
  rmd <- tempfile(fileext = ".Rmd")
  html <- sub("Rmd$", "html", rmd)
  on.exit(unlink(c(rmd, html)), add = TRUE)
  writeLines(metacheck::report_qmd(module_output, paper), rmd, useBytes = TRUE)
  pandoc <- tryCatch(metacheck:::.report_pandoc_dir(), error = function(e) NULL)
  if (!is.null(pandoc)) {
    old <- Sys.getenv("RSTUDIO_PANDOC", unset = NA)
    Sys.setenv(RSTUDIO_PANDOC = pandoc)
    on.exit(if (is.na(old)) Sys.unsetenv("RSTUDIO_PANDOC") else Sys.setenv(RSTUDIO_PANDOC = old), add = TRUE)
  }
  rmarkdown::render(rmd, output_file = basename(html), output_dir = dirname(html),
                    quiet = TRUE, envir = new.env(parent = globalenv()))
  paste(readLines(html, warn = FALSE, encoding = "UTF-8"), collapse = "\n")
}

add_checks <- function(result_path, asked, zip = NULL, out_path) {
  if ("reproducibility_check" %in% asked) {
    stop("reproducibility_check runs the paper's code and needs the server's sandbox; ",
         "it cannot be added here.", call. = FALSE)
  }
  unknown <- setdiff(asked, metacheck::module_list()$name)
  if (length(unknown)) stop("metacheck ", as.character(utils::packageVersion("metacheck")),
                            " has no check named ", paste(unknown, collapse = ", "), call. = FALSE)
  txt <- read_text(result_path)
  # the paper as converted, written to a file exactly as it is stored, for
  # metacheck to read as the server does on a repeated check
  raw <- jsonlite::fromJSON(txt, simplifyVector = FALSE)
  if (!is.list(raw$paper) || !length(raw$paper)) stop("the result does not hold the paper as converted", call. = FALSE)
  paper_file <- tempfile(fileext = ".json")
  on.exit(unlink(paper_file), add = TRUE)
  writeLines(jsonlite::toJSON(raw$paper, auto_unbox = TRUE, null = "null", digits = NA), paper_file, useBytes = TRUE)
  paper <- metacheck::read(paper_file)
  if (!length(paper$paper_id) || !NROW(paper$text)) stop("the stored paper could not be read", call. = FALSE)
  stored <- from_json(txt)$modules %||% list()
  rm(raw, txt)

  session <- tempfile("metacheck-repo-files")
  cache <- tempfile("metacheck-cache")
  on.exit(unlink(c(session, cache), recursive = TRUE), add = TRUE)
  options(metacheck.repo_cache.dir = cache)
  n_files <- use_downloaded(zip, session)

  run <- checks_to_run(asked)
  fetch <- list(max_file_size = MAX_FILE_MB, max_download_size = MAX_DOWNLOAD_MB)
  args <- list(code_check = fetch, data_check = fetch)
  if ("scale_check" %in% run) args$codebook_check <- list(extract_scales = TRUE, scale_report = FALSE)
  metacheck::llm_use(FALSE)
  full <- metacheck::report_module_run(paper, run, args)
  names(full) <- vapply(full, function(r) r$module %||% "", character(1))
  missing <- setdiff(asked, names(full))
  if (length(missing)) stop("no result for ", paste(missing, collapse = ", "), call. = FALSE)

  # through JSON and back, so the page is built from exactly what is stored
  new <- from_json(as_json(lapply(full[asked], stored_form)))
  all <- stored
  all[asked] <- new[asked]
  order <- page_order(names(stored), asked, run)
  all <- all[order]
  html <- render_page(all, paper)
  if (!nzchar(html)) stop("the report page is empty", call. = FALSE)

  out <- list(metacheck_version = as.character(utils::packageVersion("metacheck")),
              modules = lapply(full[asked], stored_form), order = I(order), ran = I(run),
              files_used = n_files, report_html = html)
  writeLines(as_json(out), out_path, useBytes = TRUE)
  invisible(out)
}

# Several preprints in one R session (add_checks.py): `jobs_path` is a JSON
# file with a list of jobs, each with `result`, `checks`, `zip` (or null) and
# `out`. A job that fails writes its reason to <out>.error and the next one
# goes on.
add_checks_batch <- function(jobs_path) {
  jobs <- jsonlite::fromJSON(read_text(jobs_path), simplifyVector = FALSE)
  for (j in jobs) {
    cat(basename(j$result), "\n")
    tryCatch(
      add_checks(j$result, unlist(j$checks), j$zip, j$out),
      error = function(e) writeLines(conditionMessage(e), paste0(j$out, ".error"), useBytes = TRUE))
  }
}

if (sys.nframe() == 0) {
  a <- commandArgs(TRUE)
  batch <- length(a) >= 2 && identical(a[1], "--batch")
  if (!batch && length(a) < 4) {
    stop("usage: add_checks.R <result.json> <checks> <files.zip or -> <out.json> [<metacheck folder>]\n",
         "   or: add_checks.R --batch <jobs.json> [<metacheck folder>]")
  }
  folder <- if (batch) a[3] else a[5]
  if (!is.na(folder) && nzchar(folder)) {
    suppressMessages(devtools::load_all(folder, quiet = TRUE))
  } else {
    suppressMessages(library(metacheck))
  }
  # the function that makes a result fit for JSON, as the server uses it
  source(system.file("plumber", "utils", "helpers.R", package = "metacheck"), local = FALSE)
  if (batch) {
    add_checks_batch(a[2])
  } else {
    add_checks(a[1], strsplit(a[2], ",", fixed = TRUE)[[1]], if (identical(a[3], "-")) NULL else a[3], a[4])
  }
}
