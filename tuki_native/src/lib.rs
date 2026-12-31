//! Searching for TukiCode, the only task where Python takes seconds.
//!
//! tools/search_tools.py has the same functions in Python for installations
//! without this module. Both must give the same answers.

use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use std::path::{Path, PathBuf};
use std::time::{Duration, Instant};

mod search;

/// Line number, whether it matches, and its text.
type FoundLines = Vec<(usize, bool, String)>;
/// The lines of each file, and notices for the reader.
type SearchResult = (Vec<(PathBuf, FoundLines)>, Vec<String>);

/// Search file contents. Returns ([(path, [(line number, is match, text)])], notices).
#[pyfunction]
#[pyo3(signature = (query, root, extensions, case_sensitive, context, max_matches, ignored, max_line_length, max_file_size, time_limit))]
#[allow(clippy::too_many_arguments)]
fn search_code(
    py: Python<'_>,
    query: &str,
    root: PathBuf,
    extensions: Vec<String>,
    case_sensitive: bool,
    context: usize,
    max_matches: usize,
    ignored: Vec<String>,
    max_line_length: usize,
    max_file_size: u64,
    time_limit: f64,
) -> PyResult<SearchResult> {
    let pattern = compile(query, !case_sensitive)?;
    let options = search::Options {
        extensions,
        context,
        max_matches,
        ignored,
        max_line_length,
        max_file_size,
        deadline: Instant::now() + Duration::from_secs_f64(time_limit.clamp(0.0, 3600.0)),
    };
    // The interface keeps running while this works.
    Ok(py.allow_threads(|| search::search(&pattern, &root, &options)))
}

/// Find files whose name, or path from the root, matches a regular expression.
#[pyfunction]
fn find_files(
    py: Python<'_>,
    regex: &str,
    root: PathBuf,
    whole_path: bool,
    max_depth: usize,
    ignored: Vec<String>,
    limit: usize,
) -> PyResult<Vec<PathBuf>> {
    let pattern = compile(regex, false)?;
    Ok(py.allow_threads(|| search::find(&pattern, Path::new(&root), whole_path, max_depth, ignored, limit)))
}

fn compile(pattern: &str, ignore_case: bool) -> PyResult<regex::Regex> {
    regex::RegexBuilder::new(pattern)
        .case_insensitive(ignore_case)
        .build()
        .map_err(|error| PyValueError::new_err(error.to_string()))
}

#[pymodule]
fn tuki_native(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add("__version__", env!("CARGO_PKG_VERSION"))?;
    m.add_function(wrap_pyfunction!(search_code, m)?)?;
    m.add_function(wrap_pyfunction!(find_files, m)?)?;
    Ok(())
}
