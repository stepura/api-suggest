-- Расширения ставятся до схемы: Docker выполняет *.sql по алфавиту.
-- В образе postgres:15-bookworm они есть в пакете postgresql-contrib,
-- но включаются явно, чтобы ошибка была видна сразу при первом старте.
CREATE EXTENSION IF NOT EXISTS pg_trgm;
CREATE EXTENSION IF NOT EXISTS fuzzystrmatch;
