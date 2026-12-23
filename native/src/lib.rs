//! A provider/model index over a single immutable catalog snapshot. Raw JSON
//! spans avoid retaining a second tree of per-field heap allocations.
use indexmap::IndexMap;
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use serde_json::value::RawValue;
use std::ops::Range;

mod web;

type Object<'a> = IndexMap<String, &'a RawValue>;
struct Provider {
    metadata: String,
    entries: IndexMap<String, Range<usize>>,
}

#[pyclass(frozen, module = "_fnos_catalog")]
struct Catalog {
    text: String,
    index: IndexMap<String, Provider>,
}

impl Catalog {
    fn parse(text: String) -> Result<Self, String> {
        let data: IndexMap<String, Object> =
            serde_json::from_str(text.trim_start_matches('\u{feff}')).map_err(|e| e.to_string())?;
        if data.is_empty() {
            return Err("empty catalog".into());
        }
        let base = text.as_ptr() as usize;
        let mut index = IndexMap::new();
        let empty: &RawValue = serde_json::from_str("{}").unwrap();
        for (provider, mut fields) in data {
            let models: Object = match fields.get_mut("models") {
                Some(value) => serde_json::from_str(std::mem::replace(value, empty).get())
                    .map_err(|e| e.to_string())?,
                None => IndexMap::new(),
            };
            let metadata = serde_json::to_string(&fields).map_err(|e| e.to_string())?;
            let mut entries = IndexMap::with_capacity(models.len());
            for (id, raw) in models {
                let val = raw.get();
                if !val.starts_with('{') {
                    return Err("invalid model record".into());
                }
                let offset = val.as_ptr() as usize - base;
                entries.insert(id, offset..offset + val.len());
            }
            index.insert(provider, Provider { metadata, entries });
        }
        Ok(Self { text, index })
    }
}

#[pymethods]
impl Catalog {
    #[new]
    fn new(py: Python<'_>, path: std::path::PathBuf) -> PyResult<Self> {
        py.detach(move || {
            let text = std::fs::read_to_string(path)?;
            Self::parse(text).map_err(PyValueError::new_err)
        })
    }
    fn providers(&self) -> Vec<(&str, &str)> {
        self.index
            .iter()
            .map(|(name, p)| (name.as_str(), p.metadata.as_str()))
            .collect()
    }
    fn ids(&self, provider: &str) -> Option<Vec<String>> {
        Some(self.index.get(provider)?.entries.keys().cloned().collect())
    }
    fn record(&self, provider: &str, model: &str) -> Option<&str> {
        self.text
            .get(self.index.get(provider)?.entries.get(model)?.clone())
    }
}

#[pymodule]
fn _fnos_catalog(module: &Bound<'_, PyModule>) -> PyResult<()> {
    module.add_class::<Catalog>()?;
    module.add_class::<web::Asset>()
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn raw_entries_preserve_order_and_unicode() {
        let catalog =
            Catalog::parse(r#"{"p":{"models":{"z":{"name":"雪"},"a":{}}}}"#.into()).unwrap();
        assert_eq!(catalog.ids("p").unwrap(), ["z", "a"]);
        assert_eq!(catalog.record("p", "z"), Some(r#"{"name":"雪"}"#));
        assert!(catalog.record("p", "x").is_none());
        assert!(Catalog::parse("{}".into()).is_err());
        assert!(Catalog::parse("{".into()).is_err());
    }
}
