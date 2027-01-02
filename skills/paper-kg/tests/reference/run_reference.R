# Run the generated statements through R statcheck and R scrutiny (step 2 of 3; see README.md).
# Run: LC_ALL=C.UTF-8 Rscript run_reference.R OUT_DIR      (needs the CRAN packages statcheck and scrutiny)
suppressMessages({library(statcheck); library(scrutiny)})
out_dir <- commandArgs(trailingOnly = TRUE)[1]

x <- read.csv(file.path(out_dir, "statcheck_cases.csv"), stringsAsFactors = FALSE, encoding = "UTF-8")
texts <- paste0("Result: ", x$text, ".")  # statcheck reads a z only after a character that is not a letter
run <- function(...) {
  r <- as.data.frame(statcheck(texts, messages = FALSE, ...))
  stopifnot(!anyDuplicated(r$source))
  r[match(seq_along(texts), as.integer(as.character(r$source))), ]
}
a <- run()                     # the defaults: "p = .000" is always an error
b <- run(pZeroError = FALSE)   # "p = .000" is read as p < .0005
write.csv(data.frame(id = x$id, extracted = !is.na(a$error), computed_p = a$computed_p,
                     error = a$error, decision_error = a$decision_error,
                     error_p_zero_allowed = b$error, decision_error_p_zero_allowed = b$decision_error),
          file.path(out_dir, "statcheck_r.csv"), row.names = FALSE)

g <- read.csv(file.path(out_dir, "grim_cases.csv"), colClasses = c("integer", "character", "integer", "integer"))
digits <- nchar(sub("^[^.]*\\.?", "", g$mean))
grim_with <- function(rounding) mapply(function(m, d, n, i)
  grim(x = as.numeric(m), digits_x = d, n = n, items_averaged = i, data_type = "integer", rounding = rounding),
  g$mean, digits, g$n, g$items)
g$consistent <- grim_with("up_or_down")   # the default
g$consistent_truncated <- grim_with("trunc")
write.csv(g, file.path(out_dir, "grim_r.csv"), row.names = FALSE)

cat("statcheck", as.character(packageVersion("statcheck")), "| scrutiny", as.character(packageVersion("scrutiny")),
    "| R", as.character(getRversion()), "\n")
cat("statements", nrow(x), "| read by statcheck", sum(!is.na(a$error)), "| means", nrow(g), "\n")
