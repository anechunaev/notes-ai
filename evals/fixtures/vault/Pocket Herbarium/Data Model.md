# Pocket Herbarium: Data Model

- Specimen: id, species_id, photo_paths[], lat, lon, found_at, notes
- Species: id, latin_name, common_names{lang: name}, family
- Collection: id, name, specimen_ids[]

Storage: SQLite on the device. Photos as files, referenced by path. Sync later via
CRDTs so two phones can merge collections without conflicts.
