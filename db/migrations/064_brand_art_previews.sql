-- Brand-art redraws go to a preview that Al approves before it is
-- published (DEPLOY_RUNBOOK.md 6gq).
--
-- Al (2026-11-15), on the plan after the Hammer brand-store session found
-- Blacklist's logo recolored in the live hero: "yes do all four for the
-- brand art" --
--   1. turn off the weekly redraw for all six brands now;
--   2. make every redraw save to a preview address, with nothing going
--      live until Al approves it;
--   3. fix the prompt and add a color check;
--   4. redraw Hammer hero-1 and Brunswick hero-2 to previews for review.
--
-- The weekly sweep (058's default triggers) replaced every brand's heroes
-- on 2026-11-10 with nobody looking, including Motiv art Al had approved on
-- 11-04. Taking 'weekly_sweep' out of each task's triggers stops it at the
-- next dispatch (dispatch drops any due slot whose rule isn't listed), so
-- this part works before the code deploy too. The column default loses it
-- as well, so a new brand's task doesn't start with it.
--
-- The preview_* columns hold a drawn-but-unapproved image: its keys (under
-- brand-art/<slug>/preview/, a new name each draw so the CDN never shows
-- an old one), and the featured list, alt, method and input hash that go
-- live with it on approval. The partner API reads only the live columns,
-- so nothing here reaches a partner until approve_brand_art_preview copies
-- it over.

alter table brand_art_slots
    add column if not exists preview_image_key      text,
    add column if not exists preview_image_key_16x9 text,
    add column if not exists preview_featured       jsonb,
    add column if not exists preview_alt            text,
    add column if not exists preview_method         text,
    add column if not exists preview_input_hash     text,
    add column if not exists preview_trigger        text,
    add column if not exists preview_generated_at   timestamptz;

update tasks set triggers = triggers - 'weekly_sweep', updated_at = now()
where kind = 'brand_art' and triggers ? 'weekly_sweep';

alter table tasks alter column triggers
    set default '["ball_released", "line_changed", "photo_changed", "params_changed", "companion_stock", "manual"]';
