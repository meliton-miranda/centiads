-- Banca: botón (CTA) elegido para el anuncio; null = igual que el anuncio base de la campaña
alter table cockpit.centiads_banca add column if not exists cta text;
