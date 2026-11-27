-- Banca: nuevo estado "borrador" (subido a Meta en pausa desde Centiads)
alter table cockpit.centiads_banca drop constraint if exists centiads_banca_status_check;
alter table cockpit.centiads_banca add constraint centiads_banca_status_check
  check (status in ('en_espera', 'publicar', 'borrador', 'publicado', 'descartado'));
