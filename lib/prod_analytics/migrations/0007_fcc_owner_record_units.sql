-- A signed owner approval may cover several units (FilmCrewCodex ADR-0031: subject.units). One owner action stays
-- one intervention row; the units it covered are kept as a JSON list. fcc_unit/unit_id stay set for single-unit
-- records and are NULL for a batch.
ALTER TABLE fcc_intervention ADD COLUMN fcc_units TEXT;
