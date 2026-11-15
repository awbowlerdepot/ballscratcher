"""
Generates a full, bowling.com-style "ball review" article per product --
Al: "Do you think we generate ball review article like the one here
[bowling.com's Storm Equinox Hybrid review]... We could use all the video
transcripts to create a FAQ that is meaningful dynamicly based on what is
being talked about in the videos. We also have alot of content already
accumulated from all the sources... We would want to use this on
bowlerdepot.com and could have another project that is the front end but
this could be the backend that pulls together all the creative and
content for the frontend. We could use the same video filter that we are
using for the existing embed."

Scoped via follow-up questions (see 022_product_articles.sql's header
comment for the full framing): full article, not just the FAQ; requires
admin review before public_api ever exposes it; only generated once a
product clears the same bar video_reviews_summary uses (>=1 approved,
summarized video) with blocked_video_channels (021_blocked_video_
channels.sql) excluded -- reusing the exact same competitor-channel
filter bowlerdepot_video_sync already applies, per Al's explicit ask.

Same Bedrock-via-boto3 wire format as src/video_summarizer/app.py
(anthropic_version + messages, InvokeModel) -- this module asks for a
much bigger, STRUCTURED response (a single JSON object matching this
project's product_articles columns) instead of one plain-text paragraph,
so parse_article_json exists to pull that back apart reliably (Bedrock
sometimes wraps JSON in a ```json fence even when asked not to -- this
strips that before parsing rather than failing on it).

What actually goes into the prompt, and why "use all the transcripts"
needed a real design decision: video_summarizer's rollup only ever reads
each video's already-generated summary (short, cheap, already exists).
Al's FAQ ask specifically wants the dynamic FAQ grounded in what
reviewers ACTUALLY say, not just the already-condensed summary -- a
summary is exactly the kind of thing that would flatten "someone asked
about drilling layout at 4:12" into a generic sentence. So this module
sends BOTH: every qualifying video's summary (full context, cheap) and a
bounded excerpt of its transcript (DEFAULT_TRANSCRIPT_EXCERPT_CHARS per
video, capped total across all videos via DEFAULT_MAX_TOTAL_TRANSCRIPT_
CHARS) specifically so the FAQ can surface real, specific things
reviewers discussed rather than reading like a template.

Sibling/"line" comparison: there is no real product-line/family grouping
concept in this schema (see infer_sibling_products' own docstring) --
this heuristically infers siblings by stripping cover/finish qualifier
words off the product name and matching same-brand products with the
same resulting "line name". Expected to sometimes be wrong; the whole
article (including this) goes through admin review before publishing,
same as everything else here.

Structured, not HTML: the comparison_table/who_should_buy/who_should_
skip/pros/cons/faq fields are all plain lists/dicts a future, separate
frontend project can render however it wants -- see Al's own framing,
quoted above. Real spec VALUES (RG, differential, cover material, core
name, etc.) are deliberately NOT written into product_articles at all;
comparison_table only carries the LLM's qualitative synthesis (read/
backend/best-night narrative) per sibling, keyed by product_id -- the
actual numbers get joined from the live products/product_skus/cores/
coverstocks tables at READ time (by the eventual public_api endpoint),
so a later spec correction doesn't require regenerating the article.

Article images (023_product_article_images.sql; mechanism went through
THREE rewrites, 024/025/026 -- see v4 below for where this landed and
why): Al's follow-up ask, "can we have it generate some images for the
article from the bowling ball images and using the article to give it
some context" -- scoped via a follow-up AskUserQuestion exchange to
generate BOTH an action/lifestyle hero shot and a stylized product hero
shot, automatically in this same Lambda run (both the daily batch and the
on-demand regenerate path), gated behind the article's existing
pending/approved/rejected review same as the text. Image generation is
deliberately best-effort and non-fatal: if it fails (bad reference photo,
API error, etc.) the article's own text still stores and goes to review
-- see generate_article_image_candidates' own docstring.

Mechanism history, briefly (full reasoning lives in each migration's own
header comment -- this is a pointer, not a repeat):
  - v1 (023): a single Stable Diffusion image-to-image call per variant,
    conditioned on the product's real reference photo. Al's feedback:
    the images weren't good, needed a specific aspect ratio, and the
    ball itself must never be altered.
  - v2 (024): reacting to "never alter the ball" literally -- a
    three-step pipeline (Bedrock Remove Background cuts the ball out
    untouched, a separate text-to-image call generates a background,
    Pillow composites them). This technically satisfied "never altered"
    but Al's review of real reference examples found the RESULT wasn't
    what he wanted, backgrounds should be driven by the product's own
    NAME/branding rather than generic, and -- verbatim -- "I think we
    are trying to be to technical on this maybe there is a better ai
    model for this." Asked directly, Al confirmed he'd trade the "never
    altered" guarantee for better, simpler results.
  - v3 (025): back to a SINGLE Stable Diffusion image-to-image call per
    variant, theme-driven prompt, letterboxed reference canvas for
    aspect ratio. Shipped, and Al sent back real screenshots: the ball's
    own surface graphics/logo text came out GARBLED ("Voiid"/"Bowing"
    instead of the real brand text), and the backgrounds were poor --
    verbatim, "looks like dropping the cutout was a bad idea... The ball
    needs to be mostly untouched... The background couldn't be worse."
  - v4 (026, current): Al's concrete ask was explicit -- "The ball needs
    to be masked to get rid of anything that is in the image now, white
    mostly. Then that needs to be places in a scene based on its name.
    The fallout is a perfect example of this" -- then sent a THIRD
    reference, from a tool called yeri.ai, built from the prompt
    "generate a scene depicting a Fallout environment and then place the
    ball in the reference image into that scene, match the color scheme
    of the reference image." That result was visibly better than
    anything Stability/Bedrock had produced (real ambient lighting/
    shadow on the ball, no hard-pasted edge) -- researched what's behind
    it: Google's Gemini 2.5 Flash Image model ("Nano Banana"), documented
    by Google itself as built for exactly this ("put an object into a
    scene... maintain character consistency"), a genuinely different
    capability from Stability's single-image text-to-image/image-to-
    image models. Confirmed Gemini image models are NOT on Bedrock as of
    this writing -- reaching it means calling Google's own Gemini API
    directly (see call_gemini_for_image), a new outbound HTTPS call and a
    new API key secret, not an AWS-internal one. Asked Al directly
    whether to add this non-Bedrock provider: yes, ALONGSIDE the existing
    Bedrock/Stability path, not instead of it.

    v4 also changes HOW an image gets chosen: asked directly, Al wants a
    per-article candidate picker, not a system-wide default model -- see
    026_product_article_image_candidates.sql. Every run generates 3
    candidates per shot (2 from Gemini via call_gemini_for_image, 1 from
    the revived v2 Stability mechanism -- call_bedrock_remove_background
    + build_background_prompts + call_bedrock_generate_background +
    composite_ball_on_background, all stored, and an admin picks the best
    one in the Articles review tab (admin_api.select_article_image_
    candidate) instead of the pipeline silently committing to whichever
    came out first. The first-generated candidate for each shot (a
    Gemini one, since Gemini is listed first) is auto-selected as the
    live default so the public site always has SOMETHING before a human
    reviews it, same "best-effort now, refined by review later" posture
    the rest of this feature already uses.

  - v5 (2026-09-04, no new migration): Al, having reviewed enough real
    candidates through the picker, concluded the Stability/composite
    candidate "will never be better than the Gemini images" and asked to
    turn it off. Done as a toggle (ENABLE_STABILITY_CANDIDATES = False),
    not a rip-out -- the whole Stability/composite mechanism (Remove
    Background + background generation + Pillow compositing) has already
    been rewritten and revived twice in this module's own history (v2,
    then again in v4) whenever Gemini itself became unavailable/
    unsuitable for a stretch, so it stays in place as a one-line-flip
    fallback rather than being deleted a third time. With Stability off,
    generate_article_image_candidates also skips the Remove Background
    call entirely (there is nothing left that needs the cutout), not just
    the composite step, so disabling this doesn't leave a wasted Bedrock
    call in place. NUM_GEMINI_CANDIDATES_PER_VARIANT went from 2 to 3 so
    the review picker still gets 3 real options per shot -- all Gemini,
    just three independent attempts instead of two -- rather than quietly
    shrinking the candidate picker down to a straight A/B.

Model/provider choice, researched (not assumed) before building, same
defensive posture as the text model's own us-west-1 CRIS situation above.
Amazon Nova Canvas is Legacy with an EOL of 2026-09-30 (weeks away) and
was never available in us-west-1 to begin with (only us-east-1/eu-west-1/
ap-northeast-1, all Legacy). Amazon Titan Image Generator G1 v2 is
ALREADY past its EOL (2026-06-30). Neither supports Geo/Global cross-
Region inference profiles at all, so there's no CRIS workaround for
either. Stability AI Stable Diffusion 3.5 Large (`stability.sd3-5-large-
v1:0`) is kept for the ONE Bedrock/composite candidate per shot -- only
available in `us-west-2` (Oregon) on Bedrock, not this stack's own home
Region (`us-west-1`); the image Bedrock client is constructed with an
explicit `region_name` (see handler(), BEDROCK_IMAGE_REGION), a plain
cross-Region API call, not CRIS (image models don't support it). Remove
Background (Stability AI Image Services, `us.stability.stable-image-
remove-background-v1:0`) is BACK as of v4 for that same composite
candidate -- see the Geographic-CRIS IAM shape this needs (already solved
once, see DEPLOY_RUNBOOK's 6t section for that saga's full history; v4
reuses that exact, already-correct policy shape rather than re-deriving
it) and BEDROCK_REMOVEBG_REGION (`us-east-1`, a THIRD Region, distinct
from both `us-west-1` and `us-west-2`).

    v5 (current): Al's constraint changed after v4 shipped -- "what if we
    can only use Application Default Credentials instead of an API key".
    ADC as a literal concept (automatic credential discovery via a GCP
    metadata server) doesn't exist for a Lambda running on AWS -- there is
    no GCP metadata server to discover. Asked Al directly which ADC-style
    approach to use instead (a GCP service-account JSON key vs Workload
    Identity Federation from AWS vs not building this at all); he picked
    the service-account JSON key. A service account authenticates via
    standard GCP IAM/OAuth2 (Bearer token), which the Gemini DEVELOPER API
    (generativelanguage.googleapis.com, what v4 called) does not accept at
    all -- only Vertex AI's own generateContent endpoint does. So v5 is a
    provider-surface switch, not just an auth-header swap: Gemini is now
    called via Vertex AI (`{region}-aiplatform.googleapis.com`, see
    call_gemini_for_image), authenticated with a Bearer access token
    minted from a service account's JSON key (see mint_gemini_access_
    token) rather than an `x-goog-api-key` header.

    v5 ALSO had to change which Gemini model gets called: researched (not
    assumed) whether gemini-2.5-flash-image -- the model v4 shipped
    against -- is even available on Vertex AI, and found Google's own
    migration notebook carries an explicit notice that gemini-2.5-flash-
    image "will be retired" on this exact platform on 2026-10-02, weeks
    away from when this v5 work started. Shipping v5 against a model that
    dies in weeks would just trade one broken thing for another, so this
    was surfaced to Al directly before writing any code; he picked Gemini
    3 Pro Image ("Nano Banana Pro", `gemini-3-pro-image`) over the
    cheaper/faster Gemini 3.1 Flash Image successor and over staying on
    the doomed 2.5 model -- see DEFAULT_GEMINI_IMAGE_MODEL_ID.

    REAL INCIDENT (2026-09-04), id claim CORRECTED same day: the first
    live call against the bare `gemini-3-pro-image` id returned a Vertex
    AI 404 ("Publisher model ... was not found or your project does not
    have access to it"). This was initially (and wrongly) diagnosed as a
    missing `-preview` suffix, based on secondary sources (an AI search
    summary, third-party API-proxy listings, developer-forum thread
    titles) -- the id was changed to `gemini-3-pro-image-preview` and
    shipped. Al disputed that fix from direct knowledge; checking GCP
    Console's own Model Garden version table directly (not inferred, not
    a search summary) settled it:
        gemini-3-pro-image           2026-05-27   Generally Available
        gemini-3-pro-image-preview   2025-11-20   Preview (older snapshot)
    The bare id is correct and current -- reverted back to it. The 404
    was therefore NOT an id-string problem after all. Confirmed on the
    very next real invocation: with the id fixed, the SAME 404 still
    came back -- and its error message this time linked straight to
    Vertex AI's own locations doc, which was the tell. `DEFAULT_GEMINI_
    REGION` was `us-central1`; Google's own official sample code for this
    model uses `location="global"`. That's not just a different
    `locations/` path segment either -- Vertex AI's "global" location
    also uses a different HOST (bare `aiplatform.googleapis.com`, no
    per-Region subdomain prefix), which call_gemini_for_image's original
    URL-building code never accounted for. Both fixed together: `DEFAULT_
    GEMINI_REGION` is now `"global"`, and call_gemini_for_image branches
    on the host shape. Not yet reconfirmed against a live call -- if this
    still 404s or comes back 403, that points at allowlist/access gating
    instead (real developer-forum threads describe that for various
    Gemini 3 models, not confirmed for this exact GA id). Until fully
    confirmed, `gemini-2.5-flash-image` (still working, not retiring
    until 2026-10-02) remains the fallback if Al wants one.

    Token minting deliberately does NOT pull in `google-cloud-aiplatform`
    or `google-genai` (both heavy, protobuf/grpc-backed SDKs this project
    has consistently avoided -- v4's own docstring made that same call for
    the exact same reason). It uses `google-auth` alone (pure Python +
    `cryptography`, no protobuf/grpc) purely for its JWT-bearer OAuth2
    token-exchange logic (`google.oauth2.service_account.Credentials` +
    `google.auth.transport.requests.Request`), then makes the actual
    generateContent call as a plain `requests.post` against Vertex AI's
    REST endpoint -- same "raw JSON body, no heavy SDK" style this module
    already uses for every Bedrock InvokeModel call, and the same style
    v4's own call_gemini_for_image already used against the Developer API
    (only the URL, model id, and auth header actually change; the request
    body shape and response parsing are unchanged from v4, since Vertex
    AI's generateContent mirrors the Developer API's own request/response
    shape almost exactly -- confirmed via Google's own Vertex AI Gemini
    3 Pro Image sample notebook, not assumed).

    The service account's JSON key is stored whole as a Secrets Manager
    secret (GEMINI_SERVICE_ACCOUNT_SECRET_ARN, replacing v4's GEMINI_
    API_KEY_SECRET_ARN) -- same "structured JSON secret, fetched once via
    boto3 secretsmanager, never hardcoded" convention get_db_connection
    already uses for DB credentials, except here the secret's JSON *is*
    the service-account key file verbatim (it already carries its own
    project_id field, so there's no separate GeminiProjectId parameter to
    configure -- only a GEMINI_REGION env var for the Vertex AI location,
    since the key file has no opinion on that). IMPORTANT: as with v4's
    own Developer-API integration, this module's Vertex AI request/
    response handling is built from Google's own published REST examples
    and sample notebook, NOT verified against a live invocation from
    inside this environment (no outbound access to *.googleapis.com from
    this sandbox, no real service-account key to test with) -- confirm on
    the first real invocation, don't assume it's exactly right.

    v6 (2026-09-04), REAL INCIDENT: Al reported "the square product
    images are not coming through anymore" -- clarified through follow-up
    to mean specifically the product_shot (1:1) article-image candidates
    in the Articles review picker, which he confirmed were showing ZERO
    candidates while action_shot kept working. Diagnosed from CloudWatch
    logs (Al ran `aws logs tail` against this function's log group):
    every product_shot Gemini call was failing with a plain Vertex AI
    `429 RESOURCE_EXHAUSTED`, not a 400/404 and not anything aspect-ratio
    specific. The two variants make an otherwise-identical call (same
    model, same reference image, same auth), so there's no per-value
    reason Vertex AI would single out "1:1" -- the real cause was
    ORDERING: generate_article_image_candidates ran all of action_shot's
    NUM_GEMINI_CANDIDATES_PER_VARIANT Gemini attempts before starting any
    of product_shot's, so action_shot (always first) consumed whatever
    burst/per-minute quota Vertex AI enforces for this model, and
    product_shot (always second, moments later, in the same invocation)
    reliably found nothing left. This was a LATENT problem, not a new
    one -- it was invisible before v5 because product_shot always had a
    guaranteed non-Gemini fallback (the Stability/composite candidate).
    v5 removed that fallback (ENABLE_STABILITY_CANDIDATES = False) at the
    same time it raised NUM_GEMINI_CANDIDATES_PER_VARIANT from 2 to 3 --
    50% more Gemini load per product with no safety net left -- which is
    what turned an invisible quota-ordering issue into a total,
    deterministic "product_shot never works" outage.

    Fixed two ways, together (see call_gemini_for_image's own "REAL
    INCIDENT, part three" comment and generate_article_image_candidates'
    own "v6" docstring section for the mechanics): (1) get_gemini_
    requests_session() gives call_gemini_for_image a retry-with-backoff
    session for 429/5xx, reusing the exact urllib3 Retry convention
    scripts/backfill_core_ids.py already established for this same class
    of "probably transient" error; (2) generate_article_image_candidates
    now interleaves the two variants' Gemini attempts (action/product/
    action/product/...) instead of finishing one before starting the
    other, so if a hard quota ceiling still isn't cleared by the retries,
    it's shared between both variants rather than always landing entirely
    on whichever one happens to run second. Neither NUM_GEMINI_
    CANDIDATES_PER_VARIANT nor ENABLE_STABILITY_CANDIDATES changed --
    this is purely about not starving one variant of the same shared
    quota the other variant already used up.

INVOCATION CAP (2026-09-06): the scheduled DailySchedule sweep (see
handler, list_products_needing_article) used to fetch and process EVERY
eligible product in one invocation with no limit. Al asked "how many will
get generated by the daily sweep" and a direct SQL count came back 53 --
each of which costs one Bedrock text call plus up to NUM_GEMINI_
CANDIDATES_PER_VARIANT * 2 (6) Gemini image calls, several of which retry
with backoff on a 429 (see v6 above). At 600s (this function's Timeout),
53 products was a real risk of the invocation timing out mid-run and
losing whatever in-flight product's work hadn't been committed yet --
this was flagged as a known risk before ever being fixed, and this same
session separately confirmed the account's Lambda concurrency ceiling
sits at only 10 (see template.yaml's AdminApiFunction comment), making it
more important than before that any one invocation actually finish
within its window rather than run long and hold a scarce execution slot.

Fixed the same way video_discovery bounds MAX_SEARCHES_PER_INVOCATION:
list_products_needing_article now takes an optional max_products and
applies it as a plain SQL LIMIT (already ordered by p.id, so this is
deterministic -- the same lowest-id products lead every run rather than a
random subset). handler() reads MAX_PRODUCTS_PER_INVOCATION (default
DEFAULT_MAX_PRODUCTS_PER_INVOCATION below) for the scheduled {}/
{"batch": true} shape, but a manual invoke can override it with an
explicit {"batch": true, "limit": N} -- useful for deliberately powering
through a backlog (like the confirmed 53) in one manual run without
permanently raising the daily default. Products left over after a capped
run are untouched (list_products_needing_article's "no article row yet"
gate still applies), so they simply roll into the next scheduled run --
same non-destructive partial-completion behavior this was already
relying on before the cap existed, just now bounded on purpose instead of
by accident.

DEFAULT_MAX_PRODUCTS_PER_INVOCATION=10 is a starting estimate, not a
measured one -- there's no real per-product timing data for this
function yet (unlike video_discovery's YouTube-quota-driven number).
10 products x a generous worst-case ~45s each (text + 6 image calls with
retries) is ~450s, leaving real margin under the 600s timeout; tune this
via this function's own CloudWatch Duration metric once a few real
invocations have run under the cap.
"""
import base64
import datetime
import json
import logging
import os
import re
import time

logger = logging.getLogger()
logger.setLevel(logging.INFO)

# Same model id convention as video_summarizer/app.py -- see that
# module's own comment on why this is a Global cross-Region inference
# profile id, not a bare on-demand model id.
DEFAULT_BEDROCK_MODEL_ID = "global.anthropic.claude-haiku-4-5-20251001-v1:0"

# Stability AI Stable Diffusion 3.5 Large -- used here for the ONE
# Bedrock/composite candidate per shot (background generation only, text-
# to-image mode -- see build_background_prompts/call_bedrock_generate_
# background). See this module's own docstring for the full model/Region
# research trail (Nova Canvas Legacy/EOL 2026-09-30, Titan Image
# Generator G1 v2 already past its 2026-06-30 EOL, neither ever available
# in us-west-1 anyway). Invoked as a plain on-demand foundation model (no
# CRIS inference profile -- image models don't support Geo/Global cross-
# Region inference at all, unlike the text model above), but in a
# DIFFERENT Region than the rest of this stack -- see DEFAULT_BEDROCK_
# IMAGE_REGION just below.
DEFAULT_BEDROCK_IMAGE_MODEL_ID = "stability.sd3-5-large-v1:0"

# Stable Diffusion 3.5 Large is only available in us-west-2 (Oregon) on
# Bedrock as of this writing -- not this stack's home Region (us-west-1).
# handler() constructs the bedrock-runtime client used for background-
# generation calls with region_name=this value explicitly, separate from
# both the text model's own bedrock_client (home Region) AND the remove-
# background client below (a THIRD Region) -- a plain cross-Region API
# call, since there's no CRIS profile for image models to route through
# instead. See this module's own docstring for the full research trail.
DEFAULT_BEDROCK_IMAGE_REGION = "us-west-2"

# Stability AI Image Services' "Remove Background" -- revived in v4 (was
# removed in v3, is back for the composite candidate's cutout step). Cuts
# the product's real photo out onto a transparent background BEFORE any
# generation happens, so the ball's own pixels reach the final composite
# untouched. Part of a separate 13-model Stability editing-primitives
# collection from SD3.5 Large's own text-to-image family -- see this
# module's own docstring, and DEPLOY_RUNBOOK's 6t section for the full
# Geographic-CRIS IAM research trail this model's grant needed.
DEFAULT_BEDROCK_REMOVE_BG_MODEL_ID = "us.stability.stable-image-remove-background-v1:0"

# Stability AI Image Services' own docs/examples consistently invoke
# these "us.stability.*" model ids in us-east-1 -- not this stack's home
# Region (us-west-1), and not the same Region as the background-
# generation client above (us-west-2) either. handler() constructs a
# THIRD, separate bedrock-runtime client with region_name=this value. See
# this module's own docstring for the full research trail.
DEFAULT_BEDROCK_REMOVE_BG_REGION = "us-east-1"

# Google's Gemini 3 Pro Image ("Nano Banana Pro") -- the model actually
# behind the yeri.ai reference result Al sent was gemini-2.5-flash-image
# (see this module's own docstring for that original research trail), but
# v5's own research found Google's migration notebook explicitly warns
# gemini-2.5-flash-image "will be retired" on Vertex AI 2026-10-02 -- so
# v5 switches to its successor rather than shipping against a model that
# was weeks from breaking. Asked Al directly: he chose this (Pro) tier
# over the cheaper/faster Gemini 3.1 Flash Image ("Nano Banana 2")
# successor. NOT a Bedrock model id -- this is Google's own model id,
# passed to call_gemini_for_image which builds a URL against Vertex AI's
# generateContent endpoint (see call_gemini_for_image). If Google ships a
# newer/better image-editing model later, this is the one parameter to
# change (kept as its own constant/env var rather than hardcoded in call_
# gemini_for_image for exactly that reason).
#
# REAL INCIDENT (2026-09-04), id CORRECTED same day: a 404 against this
# bare id was initially (and wrongly) diagnosed as needing a `-preview`
# suffix -- reverted after Al pushed back and GCP Console's own Model
# Garden version table (checked directly, not inferred) showed:
#   gemini-3-pro-image           2026-05-27   Generally Available
#   gemini-3-pro-image-preview   2025-11-20   Preview  (older snapshot)
# So the bare id is correct and current; the `-preview` id is the
# superseded pre-GA snapshot, not the "real" one. The 404 was NOT an id
# problem -- see this module's own docstring for what's still open.
DEFAULT_GEMINI_IMAGE_MODEL_ID = "gemini-3-pro-image"

# Vertex AI's own default region (Google's term: "location") for calling
# Gemini/Nano Banana models -- distinct from every Bedrock Region this
# module already uses (us-west-1/us-west-2/us-east-1), since this is a
# wholly separate cloud (GCP, not AWS).
#
# REAL INCIDENT (2026-09-04), part two: this was "us-central1" through
# the model-id fix above, and every live call still 404'd -- the 404's
# own error message linked to Vertex AI's locations doc, which was the
# tell. Google's own official sample code for Gemini 3 Pro Image uses
# location="global", not a per-Region location -- switched to match.
# "global" is also a different HOST shape, not just a different
# `locations/` path value -- see call_gemini_for_image's own handling of
# that. Only change this from "global" if Al's GCP project has a
# data-residency requirement that needs a specific Region instead (and
# confirm that Region actually serves this model before assuming it will
# -- this incident is exactly why that assumption bit us twice already).
DEFAULT_GEMINI_REGION = "global"

# The single OAuth2 scope this module's service-account Bearer token
# needs -- "cloud-platform" is Google's own broad scope covering Vertex
# AI's generateContent call (there is no Vertex-AI-only narrower scope in
# Google's own documented scope list); mint_gemini_access_token requests
# exactly this one scope, nothing broader than what's actually used.
GEMINI_OAUTH_SCOPE = "https://www.googleapis.com/auth/cloud-platform"

# aspect_ratio is a TEXT-to-image-only parameter on Stable Diffusion 3.5
# Large (this module only ever calls it in text-to-image mode now, for
# background generation -- see call_bedrock_generate_background) -- Al's
# "specific aspect ratio" ask, satisfied per-variant: 16:9 for the
# action/lifestyle shot (a wide lane scene reads better landscape), 1:1
# for the stylized product shot (square reads better as a catalog/
# thumbnail image). Gemini's own imageConfig also accepts an aspectRatio
# string in the same "16:9"/"1:1" shape (see call_gemini_for_image), so
# these same values are reused for both providers rather than needing a
# second, provider-specific representation.
_ACTION_SHOT_ASPECT_RATIO = "16:9"
_PRODUCT_SHOT_ASPECT_RATIO = "1:1"
_VARIANT_ASPECT_RATIOS = {
    "action_shot": _ACTION_SHOT_ASPECT_RATIO,
    "product_shot": _PRODUCT_SHOT_ASPECT_RATIO,
}

# The v4 "try a few models, pick in the admin UI" split (see this
# module's own docstring, and 026_product_article_image_candidates.sql):
# originally 2 Gemini candidates (no reliable seed parameter to vary by --
# see GEMINI candidates' own docstring in generate_article_image_
# candidates -- so diversity comes from calling twice with a lightly
# varied prompt) plus 1 Stability/composite candidate. 3 total per shot,
# matching Al's explicit "3 candidates, automatically" answer.
#
# v5 (2026-09-04, see this module's own docstring): Al turned the
# Stability candidate off ("they will never be better than the gemini
# images") via ENABLE_STABILITY_CANDIDATES below, so NUM_GEMINI_
# CANDIDATES_PER_VARIANT went from 2 to 3 to keep 3 real candidates per
# shot for the review picker rather than shrinking it to 2. NUM_
# STABILITY_CANDIDATES_PER_VARIANT is left at 1 purely as documentation
# of what ENABLE_STABILITY_CANDIDATES would produce per shot if
# re-enabled -- it was never actually read as a loop bound (the
# Stability block in generate_article_image_candidates only ever ran
# once, unconditionally); it stays for that documentation value.
NUM_GEMINI_CANDIDATES_PER_VARIANT = 3
NUM_STABILITY_CANDIDATES_PER_VARIANT = 1

# See "INVOCATION CAP" in this module's own docstring -- bounds how many
# eligible products the scheduled DailySchedule sweep processes in one
# invocation, so a large backlog can't run this function's 600s Timeout
# out mid-loop. Not a measured number yet; revisit via CloudWatch
# Duration once real capped invocations have run. A manual {"batch":
# true, "limit": N} invoke overrides this for deliberate backlog
# catch-up (see handler).
DEFAULT_MAX_PRODUCTS_PER_INVOCATION = 10

# See v5 in this module's own docstring: the Stability/composite
# candidate consistently lost out to Gemini in real admin review, so
# Al asked to turn it off. Kept as a toggle rather than deleted -- this
# exact mechanism has already been revived once before (v4, after v3)
# when Gemini itself was unavailable/unsuitable for a stretch -- so
# flipping this back to True is a one-line fallback if that ever
# happens again, with no code to rewrite.
ENABLE_STABILITY_CANDIDATES = False

# An article is a much bigger structured generation than the rollup's
# one paragraph (title + hook + narrative + 2 bullet lists + pros/cons +
# buying tips + verdict + an FAQ array + a comparison table) -- sized
# generously so a real multi-video product doesn't get truncated
# mid-JSON, which would otherwise fail parse_article_json outright.
DEFAULT_ARTICLE_MAX_TOKENS = 3000

DEFAULT_TRANSCRIPT_EXCERPT_CHARS = 4000
DEFAULT_MAX_TOTAL_TRANSCRIPT_CHARS = 20000
DEFAULT_MAX_SIBLINGS = 4

# Cover/finish/edition qualifier words stripped off the END of a product
# name (repeatedly, since a name can carry more than one, e.g. "Equinox
# Pearl Pro") to get a heuristic "line name" for sibling matching -- see
# infer_sibling_products. Deliberately a small, conservative list: better
# to under-strip (miss a real sibling) than over-strip (merge two
# genuinely different lines that happen to share a word).
_LINE_QUALIFIER_WORDS = {
    "solid", "pearl", "hybrid", "plus", "pro", "max", "reactive",
}
_VERSION_SUFFIX_RE = re.compile(r"^(v\d+(\.\d+)?|\d+\.\d+|i{1,3}|iv)$", re.IGNORECASE)


def normalize_line_name(product_name: str) -> str:
    """Strips trailing qualifier/version words off a product name to get
    a heuristic "line name" -- "Equinox Solid" and "Equinox Hybrid" both
    normalize to "Equinox", the shared prefix bowling.com's own line
    comparison table groups on. Not a real product-family concept (see
    module docstring); this is intentionally conservative -- it only
    strips whole trailing words it recognizes, never touches the middle
    or front of a name, and returns the name unchanged if nothing at the
    end matches (e.g. "Equinox" itself, or a one-word name)."""
    if not product_name:
        return product_name
    words = product_name.split()
    while words:
        last = re.sub(r"[^a-z0-9.]", "", words[-1].lower())
        if last in _LINE_QUALIFIER_WORDS or _VERSION_SUFFIX_RE.match(last):
            words.pop()
        else:
            break
    return " ".join(words) if words else product_name


def get_db_connection():
    import boto3
    import psycopg2

    secret_arn = os.environ["DB_SECRET_ARN"]
    client = boto3.client("secretsmanager")
    secret = json.loads(client.get_secret_value(SecretId=secret_arn)["SecretString"])

    return psycopg2.connect(
        host=secret["host"],
        port=secret.get("port", 5432),
        dbname=secret["dbname"],
        user=secret["username"],
        password=secret["password"],
    )


def clear_article_generation_status(conn, product_id: str) -> None:
    """034_product_article_generation_status.sql -- Al: "images take
    forever to get generated... is there a way to show the status in
    the UI." admin_api.queue_article_generation upserts a row into
    product_article_generation_status right when it invokes this
    Lambda; handler()'s on-demand {"product_id": ...} path calls this in
    a try/finally around its actual work so the row is cleared whether
    generate_article_for_product succeeds OR raises an exception.

    Caveat worth knowing: try/finally does NOT cover the case where AWS
    kills this invocation for exceeding its own 600s Timeout -- that's a
    hard runtime freeze/kill, not a Python exception, so no application
    code (this included) runs afterward. A genuinely timed-out run will
    leave this row in place. admin-spa's polling handles that case on
    the read side instead (see get_article_generation_status's own
    comment in admin_api/service.py): elapsed time well past 600s is
    treated as "likely stuck/failed," not trusted as still-genuinely-
    running forever. delete rather than an update-a-completed_at column,
    matching this table's own "live marker, not a history log" design.
    Not called from the batch-sweep path (event with no "product_id") --
    that path never had a status row to begin with, since only the
    on-demand admin-triggered path sets one."""
    with conn.cursor() as cur:
        cur.execute("delete from product_article_generation_status where product_id = %s", (product_id,))
    conn.commit()


def list_products_needing_article(conn, max_products: int = None) -> list:
    """Products that clear the generation gate (>=1 approved, non-
    blocked-channel, summarized video -- same bar 022_product_articles.
    sql's header comment describes) and don't already have a
    product_articles row. Deliberately does NOT re-scan products that
    already have a row of any status (pending/approved/rejected) -- a
    rejected article isn't automatically retried by the batch job; an
    admin regenerating it on demand (see generate_article_for_product's
    force_regenerate) is the only path back, same as this codebase's
    other "AI got it wrong, a human asks for another attempt" flows
    rather than silent auto-retry.

    max_products (see "INVOCATION CAP" in this module's own docstring):
    when given, applied as a plain SQL LIMIT on top of the existing
    `order by p.id` -- deterministic (the same lowest-id eligible
    products lead every capped run) rather than an arbitrary subset.
    Left as None for the on-demand/uncapped case (there isn't one right
    now, but this keeps the function usable that way without a sentinel
    like 0 or -1)."""
    with conn.cursor() as cur:
        query = """
            select distinct p.id
            from products p
            join product_videos pv on pv.product_id = p.id
            left join product_articles pa on pa.product_id = p.id
            where p.published = true
              and pv.status = 'approved'
              and pv.summary is not null
              and pa.id is null
              and not exists (
                  select 1 from blocked_video_channels bvc
                  where lower(bvc.channel_title) = lower(pv.channel_title)
              )
            order by p.id
        """
        params = []
        if max_products is not None:
            query += " limit %s"
            params.append(max_products)
        cur.execute(query, params)
        return [row[0] for row in cur.fetchall()]


# --- Missing-image second pass (runbook 6dw) ---
#
# Al: "yes add the automatic image second pass". REAL INCIDENT (found in
# the 2026-10-17 health check, runbook 6dv): 5 of the week's 13 nightly
# articles came out missing an image -- Hammer 3-D Offset with neither,
# four MOTIV balls with no product shot. Vertex AI returned 429
# RESOURCE_EXHAUSTED on gemini-3-pro-image even after
# get_gemini_requests_session's retry-with-backoff, so every candidate
# for that variant failed. Nothing reported it: the article landed in
# admin as pending with a blank image slot until a human noticed.
#
# The fix is a scheduled sweep ({"image_sweep": true}, template.yaml
# ImageSweepSchedule at 07:00 and 09:00 UTC, i.e. 2h and 4h after the
# ~05:00 UTC nightly batch). It regenerates ONLY the missing variant(s),
# through the same generate_article_for_product path admin's "Regenerate
# product shot"/"Regenerate images" buttons use: regenerate_text=False,
# review status untouched, an existing image of the other variant kept.
#
# Design choices:
# - A window on generated_at, not a retry counter: only articles written
#   in the last IMAGE_SWEEP_WINDOW_HOURS are eligible. An images-only
#   regenerate stamps images_generated_at, never generated_at (see
#   update_article_images_only), so a retry can't restart its own window.
#   Two runs a day over 48h caps any one article at 4 attempts without a
#   migration -- a ball whose shots fail for a non-transient reason (no
#   source photo, logo check rejecting everything) stops costing money on
#   day 3, and is still visible in admin for a human.
# - One article at a time, inside one invocation: the whole point is to
#   stop parallel Gemini calls rate-limiting each other, so this never
#   fans out into separate invocations.
# - A time budget on top of the per-run cap: an images-only run is ~2-5
#   minutes, and the Lambda Timeout is 900s, so a new article is started
#   only with IMAGE_SWEEP_MIN_REMAINING_MS left. Whatever doesn't fit
#   waits for the next sweep.
# - Ball articles only (product_id set). Video articles (migration 040)
#   have their own image rules, and pending/approved only -- a rejected
#   article is a human's call, same as list_products_needing_article.
# - Skips a product whose generation is already in flight (a fresh
#   product_article_generation_status row) so it never races an admin
#   click; a stale row (older than the Lambda timeout) doesn't block it.
IMAGE_SWEEP_WINDOW_HOURS = 48
IMAGE_SWEEP_MAX_PER_RUN = 4
IMAGE_SWEEP_MIN_REMAINING_MS = 6 * 60 * 1000


def list_articles_missing_images(conn, window_hours: int = IMAGE_SWEEP_WINDOW_HOURS,
                                 limit: int = IMAGE_SWEEP_MAX_PER_RUN) -> list:
    """[(product_id, [missing variant, ...]), ...], oldest article first."""
    with conn.cursor() as cur:
        cur.execute(
            """
            select pa.product_id,
                   pa.action_shot_image_url is null,
                   pa.product_shot_image_url is null
            from product_articles pa
            where pa.product_id is not null
              and pa.status in ('pending', 'approved')
              and pa.generated_at > now() - make_interval(hours => %s)
              and (pa.action_shot_image_url is null or pa.product_shot_image_url is null)
              and not exists (
                  select 1 from product_article_generation_status s
                  where s.product_id = pa.product_id
                    and s.started_at > now() - interval '15 minutes'
              )
            order by pa.generated_at
            limit %s
            """,
            (window_hours, limit),
        )
        out = []
        for product_id, no_action, no_product in cur.fetchall():
            missing = [v for v, gone in (("action_shot", no_action), ("product_shot", no_product)) if gone]
            out.append((str(product_id), missing))
        return out


def set_sweep_generation_status(conn, product_id: str, mode: str) -> None:
    """Same upsert admin_api.queue_article_generation does, so admin shows
    "Generating product shot..." while the sweep works on a ball."""
    with conn.cursor() as cur:
        cur.execute(
            """
            insert into product_article_generation_status (product_id, started_at, mode)
            values (%s, now(), %s)
            on conflict (product_id) do update set started_at = excluded.started_at, mode = excluded.mode
            """,
            (product_id, mode),
        )
    conn.commit()


def sweep_missing_article_images(conn, bedrock_client, model_id: str, context=None,
                                 window_hours: int = IMAGE_SWEEP_WINDOW_HOURS,
                                 limit: int = IMAGE_SWEEP_MAX_PER_RUN, **image_kwargs) -> dict:
    """One sweep run -- see the section comment above. image_kwargs are the
    image clients/model ids/bucket handler() builds for every path.
    window_hours/limit are only overridden by a deliberate manual invoke
    ({"image_sweep": true, "window_hours": 2000, "limit": 20}) -- the
    one-time backfill of older articles the 2026-10-17 check found
    (runbook 6dw); the schedule always uses the defaults."""
    candidates = list_articles_missing_images(conn, window_hours=window_hours, limit=limit)
    logger.info("Image sweep: %d article(s) missing images", len(candidates))
    results = []
    for product_id, missing in candidates:
        remaining = context.get_remaining_time_in_millis() if context else None
        if remaining is not None and remaining < IMAGE_SWEEP_MIN_REMAINING_MS:
            logger.info("Image sweep: %d ms left, leaving the rest for the next run", remaining)
            results.append({"product_id": product_id, "missing": missing, "skipped": "time_budget"})
            continue
        mode = "images" if len(missing) == 2 else missing[0]
        set_sweep_generation_status(conn, product_id, mode)
        try:
            result = generate_article_for_product(
                conn, bedrock_client, model_id, product_id, **image_kwargs,
                force=True, regenerate_text=False, regenerate_images=True, image_variants=tuple(missing),
            )
            results.append({"product_id": product_id, "missing": missing, "result": result})
        except Exception:
            # One ball failing (a 429 storm again, a bad source photo)
            # mustn't stop the rest of the sweep.
            logger.exception("Image sweep failed for product_id=%s", product_id)
            results.append({"product_id": product_id, "missing": missing, "error": True})
        finally:
            clear_article_generation_status(conn, product_id)
    return {"checked": len(candidates), "results": results}


def fetch_product_content(conn, product_id: str) -> dict:
    """Everything this module needs to write about ONE product: specs/
    description (same select shape public_api.get_product uses for its
    detail page, minus fields an article has no use for) plus every
    qualifying video's title/channel/summary/transcript excerpt.
    Excludes blocked-channel videos the same way bowlerdepot_video_sync's
    list_videos_needing_sync does (Al's explicit ask to reuse that same
    filter here) -- a blocked competitor's video still isn't allowed to
    shape article content, same reasoning as keeping it off the
    BigCommerce push."""
    with conn.cursor() as cur:
        cur.execute(
            """
            select p.id, p.name, p.color, p.coverstock_material, p.coverstock_type,
                   p.coverstock_name, p.has_particle, p.factory_finish,
                   lower(p.weights_available) as weights_min,
                   upper(p.weights_available) as weights_max,
                   p.release_date, p.description, p.product_type,
                   b.id as brand_id, b.name as brand_name,
                   c.name as core_name, c.core_type
            from products p
            join brands b on b.id = p.brand_id
            left join cores c on c.id = p.core_id
            where p.id = %s
            """,
            (product_id,),
        )
        row = cur.fetchone()
        if row is None:
            return None
        columns = [desc[0] for desc in cur.description]
        product = dict(zip(columns, row))

        # Same exclusive-upper-bound int4range gotcha public_api.get_product
        # already documents -- Postgres normalizes weights_available to a
        # canonical "[min,max)" form, so upper() is one past the real max.
        weights_min = product.pop("weights_min", None)
        weights_max = product.pop("weights_max", None)
        if weights_min is not None and weights_max is not None:
            product["weights_available"] = f"{weights_min}-{weights_max - 1} lb"
        else:
            product["weights_available"] = None

        cur.execute(
            """
            select id, title, channel_title, summary, transcript
            from product_videos
            where product_id = %s
              and status = 'approved'
              and summary is not null
              and not exists (
                  select 1 from blocked_video_channels bvc
                  where lower(bvc.channel_title) = lower(product_videos.channel_title)
              )
            order by published_at desc nulls last, id
            """,
            (product_id,),
        )
        video_columns = [desc[0] for desc in cur.description]
        videos = [dict(zip(video_columns, r)) for r in cur.fetchall()]

    product["videos"] = videos
    return product


def fetch_existing_article(conn, product_id: str) -> dict:
    """Fetches the existing product_articles row a regenerate needs: the
    row's id (to update in place) plus performance_summary/hook, which
    generate_article_image_candidates' own prompt-building already falls
    back to whenever visual_theme is blank -- exactly the situation an
    images-only regenerate is in, since visual_theme itself is a
    transient field produced fresh by each Bedrock article-text response
    and never persisted to this table (see 025_product_article_images_
    theme_driven_pipeline.sql's own header comment). Also fetches the
    four flat image columns -- added for Al's "lock down an already-
    selected image" fix (generate_article_for_product's own docstring):
    when a variant is locked (already has a live pick), the code that
    builds the `images` dict passed into store_article/update_article_
    images_only needs the CURRENT value to write back unchanged, not
    just "leave it out of the dict" -- both of those functions' SQL
    always SETs all four image columns unconditionally (unlike update_
    article_text_only, which structurally omits them from its SET
    clause), so omitting a locked variant's key from the dict would NULL
    it out rather than leave it alone. Also fetches visual_theme
    (migration 029) -- the PERSISTED name-derived scene concept, added
    for Al's "images drifted away from matching the ball's name" report:
    an images-only regenerate needs the real theme back, not just
    performance_summary/hook, or _resolve_visual_context's fallback
    chain quietly downgrades to generic review prose every single time
    (see 029's own header comment for the full incident). Returns None
    if this product has no article row yet."""
    with conn.cursor() as cur:
        cur.execute(
            """
            select id, performance_summary, hook, visual_theme,
                   action_shot_image_key, action_shot_image_url,
                   product_shot_image_key, product_shot_image_url
            from product_articles where product_id = %s
            """,
            (product_id,),
        )
        row = cur.fetchone()
    if row is None:
        return None
    return {
        "id": row[0], "performance_summary": row[1], "hook": row[2], "visual_theme": row[3],
        "action_shot_image_key": row[4], "action_shot_image_url": row[5],
        "product_shot_image_key": row[6], "product_shot_image_url": row[7],
    }


def infer_sibling_products(conn, product: dict) -> list:
    """Heuristic-only sibling lookup -- see this module's own docstring
    and 022_product_articles.sql's header comment for why there's no
    real product-line grouping to query instead. Matches same brand_id +
    same normalize_line_name() result, excludes the product itself,
    caps at DEFAULT_MAX_SIBLINGS (an article's comparison table should
    read as a short, scannable table, not a dump of every same-brand
    product that happens to share a line name)."""
    # Not short-circuited when nothing was stripped (line_name ==
    # product["name"]) -- e.g. this product's own name has no recognized
    # qualifier word ("Equinox" itself). It should still match a sibling
    # like "Equinox Solid", whose OWN normalized line name strips down to
    # this same bare "Equinox".
    line_name = normalize_line_name(product["name"])

    with conn.cursor() as cur:
        cur.execute(
            """
            select id, name
            from products
            where brand_id = %s and id != %s and published = true and status = 'current'
            order by name
            """,
            (product["brand_id"], product["id"]),
        )
        candidates = [{"id": r[0], "name": r[1]} for r in cur.fetchall()]

    siblings = [
        c for c in candidates
        if normalize_line_name(c["name"]).lower() == line_name.lower()
    ]
    return siblings[:DEFAULT_MAX_SIBLINGS]


def build_article_prompt(product: dict, siblings: list) -> str:
    """Builds the single Bedrock prompt asking for the whole article back
    as one JSON object. Every REQUIRED field this asks for maps 1:1 to a
    product_articles column (see that migration's own column comments) --
    kept that way deliberately so parse_article_json/store_article don't
    need any renaming/reshaping logic between what Bedrock returns and
    what gets written to the DB. visual_theme (see the return value's own
    prompt text below) is the one EXCEPTION -- it's asked for here but
    deliberately NOT in _REQUIRED_ARTICLE_KEYS/not written to any column;
    it only exists to feed build_image_prompts (025_product_article_
    images_theme_driven_pipeline.sql) with a name/branding-grounded scene
    concept for the generated article images, per Al's explicit ask that
    backgrounds be driven by what the product's OWN NAME evokes (a ball
    named "Fallout" should evoke a wasteland, not a generic bowling lane)
    -- an LLM already has to reason about the product's name/branding
    connotations to write good article copy anyway, so this rides along
    on the same call rather than needing a second one. Being optional
    (not required) means an older/differently-behaving model response
    that omits it doesn't break parse_article_json -- build_image_
    prompts falls back to performance_summary/hook, same graceful
    degradation this project already uses elsewhere."""
    spec_lines = [
        f"Name: {product['brand_name']} {product['name']}",
        f"Color: {product.get('color') or 'unknown'}",
        f"Core: {product.get('core_name') or 'unknown'} ({product.get('core_type') or 'unknown'})",
        f"Coverstock: {product.get('coverstock_name') or 'unknown'} "
        f"({product.get('coverstock_type') or 'unknown'} {product.get('coverstock_material') or ''})".strip(),
        f"Factory finish: {product.get('factory_finish') or 'unknown'}",
        f"Weights available: {product.get('weights_available') or 'unknown'}",
        f"Release date: {product.get('release_date') or 'unknown'}",
    ]
    if product.get("description"):
        spec_lines.append(f"Manufacturer description: {product['description']}")

    video_blocks = []
    total_transcript_chars = 0
    for i, v in enumerate(product["videos"], start=1):
        transcript = v.get("transcript") or ""
        remaining_budget = max(0, DEFAULT_MAX_TOTAL_TRANSCRIPT_CHARS - total_transcript_chars)
        excerpt = transcript[:min(DEFAULT_TRANSCRIPT_EXCERPT_CHARS, remaining_budget)]
        total_transcript_chars += len(excerpt)
        block = (
            f"Video {i} (channel: {v.get('channel_title') or 'unknown'}, "
            f"title: {v.get('title') or 'untitled'})\n"
            f"Summary: {v.get('summary')}\n"
        )
        if excerpt:
            block += f"Transcript excerpt: {excerpt}\n"
        video_blocks.append(block)

    sibling_block = ""
    if siblings:
        sibling_names = ", ".join(f"{s['name']} (product_id: {s['id']})" for s in siblings)
        sibling_block = (
            f"\n\nThis product may be part of a line alongside these related "
            f"products from the same brand: {sibling_names}. If your source "
            "material discusses how this ball compares to them, include that "
            "in comparison_table as an array of objects with keys "
            "\"product_id\" (use the exact product_id given above), "
            "\"product_name\", \"read\" (how soon/where it reads the lane "
            "relative to this one), \"backend\" (backend motion comparison), "
            "and \"best_night\" (what kind of lane condition favors it "
            "vs this ball). Only include a sibling if you have real basis "
            "for the comparison; omit it from comparison_table otherwise. "
            "Do not invent numeric specs (RG, differential) for any ball -- "
            "leave those out entirely, they are not your job here."
        )

    return (
        "You are writing a bowling-ball review article for a retail site, in the "
        "voice of an experienced bowling pro-shop staffer -- direct, specific, "
        "grounded in what real reviewers said, never generic marketing filler. "
        "Base every factual claim ONLY on the specs and video content given below "
        "-- do not invent specs, comparisons, or reviewer opinions that aren't "
        "supported by this material.\n\n"
        "This article is about the EXACT ball named in \"Name\" below -- refer "
        "to it only by that exact name and the exact coverstock/finish given in "
        "\"Coverstock\"/\"Factory finish\" below. Bowling balls are frequently "
        "sold in multiple separate editions of the same base name (Solid, "
        "Pearl, Hybrid, Particle, etc.) with materially different performance. "
        "If the video content below turns out to actually be about a "
        "DIFFERENT edition of this ball than the one specified (a different "
        "coverstock finish/color than \"Coverstock\"/\"Factory finish\" give), "
        "do not borrow that edition's name or finish-specific performance "
        "claims for this article -- write only what's genuinely applicable to "
        "THIS edition, and lean more on the specs above than the video if they "
        "conflict. Never introduce an edition/finish word (\"Pearl\", "
        "\"Solid\", \"Hybrid\", \"Particle\") into title/hook/performance_"
        "summary/verdict/faq that does not already appear in this product's "
        "own Name/Coverstock/Factory finish above, even if that word appears "
        "in a video title or transcript below.\n\n"
        "Product specs:\n" + "\n".join(spec_lines) + sibling_block + "\n\n"
        "Video review content (from approved YouTube reviews of this ball):\n"
        + "\n".join(video_blocks) + "\n\n"
        "Return ONLY a single JSON object (no markdown fence, no commentary "
        "before or after) with exactly these keys:\n"
        "  title: a specific, benefit-driven headline for this ball\n"
        "  hook: a 2-4 sentence narrative opening anecdote that sets up the "
        "kind of situation this ball solves\n"
        "  performance_summary: 3-6 sentences synthesizing how the ball "
        "actually performs, grounded in the video content -- note real "
        "agreement AND disagreement between reviewers rather than "
        "flattening it into one voice\n"
        "  who_should_buy: array of 3-5 short bullet strings\n"
        "  who_should_skip: array of 2-4 short bullet strings\n"
        "  pros: array of 3-5 short bullet strings\n"
        "  cons: array of 2-4 short bullet strings\n"
        "  buying_tips: 2-4 sentences of practical buying/maintenance/"
        "drilling guidance, only if the source material actually supports it "
        "-- use an empty string if there's nothing real to say\n"
        "  verdict: a 2-4 sentence closing recommendation\n"
        "  faq: array of 3-6 {\"question\": ..., \"answer\": ...} objects. "
        "THIS IS THE MOST IMPORTANT PART: each question must be grounded in "
        "something specific actually discussed in the video content above "
        "(a real comparison mentioned, a real disagreement between "
        "reviewers, a specific lane condition or layout question that came "
        "up) -- not a generic template question you'd ask about any ball\n"
        "  comparison_table: array as described above, or an empty array if "
        "no siblings were given or none are actually discussed\n"
        "  visual_theme: OPTIONAL. 1-2 sentences describing a distinctive "
        "visual backdrop/scene concept a product photographer could use for "
        "this specific ball, grounded in what the ball's OWN NAME and "
        "branding evoke -- for example a ball named \"Fallout\" evokes a "
        "post-apocalyptic/nuclear-wasteland aesthetic, a ball named "
        "\"Origin\" might evoke something cosmic or primordial. If the name "
        "evokes a concrete creature, object, or symbol -- an animal "
        "(\"Black Widow\" -> a spider, its web), a substance (\"Venom\" -> a "
        "snake, fangs, dripping venom), a place or artifact -- naming that "
        "literal thing and describing it as a visible element in the scene "
        "(a spiderweb draped across the backdrop, a coiled snake worked "
        "into the surface the ball rests on) is a strong, encouraged "
        "choice, not just a color palette or mood inspired by it. That "
        "said, a mood/color-only treatment is a perfectly fine choice too "
        "when it genuinely serves the scene better -- this isn't a rule to "
        "force a literal creature into every image, just a nudge not to "
        "leave an obvious one out. Be specific and creative, not generic "
        "bowling-alley imagery, UNLESS the name genuinely has no strong "
        "thematic connotation on its own -- in that case describe an "
        "elevated, premium scene instead. Do NOT describe a human, "
        "humanoid, or costumed person/character as part of this scene -- "
        "the artwork this feeds into (see build_gemini_scene_prompt) bans "
        "human figures by default and only allows one under a narrow "
        "exception: the ball's own NAME must unambiguously name a specific "
        "mythical, legendary, or fantastical being (the word \"Viking\", "
        "\"Knight\", \"Dragon\", \"Phoenix\", or similar literally appearing "
        "in the name) -- only then may this field name that exact being as "
        "part of the scene. A name that merely evokes a mood, journey, or "
        "abstract concept (\"Quest\", \"Infinity\", \"Momentum\", \"Origin\") "
        "does NOT clear that bar and must NOT be described with a person, "
        "warrior, hero, athlete, or any other human/humanoid figure -- "
        "describe the object, creature, energy, or environment itself "
        "instead, with no figure present at all. This field is purely for "
        "generating article artwork; it is never shown to readers.\n"
    )


def call_bedrock_for_article(bedrock_client, model_id: str, prompt: str,
                              max_tokens: int = DEFAULT_ARTICLE_MAX_TOKENS) -> str:
    """Same Bedrock wire format as video_summarizer.summarize_transcript/
    generate_video_reviews_rollup -- kept as a thin, separately-mockable
    function for the same reason those are."""
    body = json.dumps({
        "anthropic_version": "bedrock-2023-05-31",
        "max_tokens": max_tokens,
        "messages": [{"role": "user", "content": prompt}],
    })
    response = bedrock_client.invoke_model(modelId=model_id, contentType="application/json",
                                            accept="application/json", body=body)
    payload = json.loads(response["body"].read())
    return payload["content"][0]["text"].strip()


_REQUIRED_ARTICLE_KEYS = (
    "title", "hook", "performance_summary", "who_should_buy", "who_should_skip",
    "pros", "cons", "buying_tips", "verdict", "faq", "comparison_table",
)


def parse_article_json(raw_text: str) -> dict:
    """Bedrock is asked for a bare JSON object but sometimes wraps it in
    a ```json ... ``` fence anyway (observed behavior with Claude models
    generally, not specific to this prompt) -- strip that before
    json.loads rather than failing outright. Raises ValueError (caller's
    job to catch, same soft-fail-per-product posture as
    bowlerdepot_video_sync's _process_one_video) if the text still isn't
    parseable JSON, or is JSON but missing a required key -- a partial/
    malformed article is worse than no article, since there's no partial-
    field review UI, the whole row is reviewed as a unit."""
    text = raw_text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Bedrock response was not valid JSON: {exc}") from exc

    missing = [k for k in _REQUIRED_ARTICLE_KEYS if k not in data]
    if missing:
        raise ValueError(f"Bedrock response JSON missing required keys: {missing}")

    return data


def fetch_reference_image_url(conn, product_id: str):
    """The product's own real photo, for use as call_bedrock_remove_
    background's input -- same canonical "pick the one best image"
    coalesce pattern public_api.service.py uses five times (is_visible
    true, order by is_thumbnail desc, display_order, id, limit 1),
    falling back to products.primary_image_url if no product_images row
    qualifies. Returns None (not a KeyError/exception) if the product has
    no image at all -- generate_article_image_candidates treats that as
    "skip images for this run", not a failure."""
    with conn.cursor() as cur:
        cur.execute(
            """
            select coalesce(
                (
                    select pi.stored_url from product_images pi
                    where pi.product_id = p.id and pi.is_visible = true
                    order by pi.is_thumbnail desc, pi.display_order, pi.id
                    limit 1
                ),
                p.primary_image_url
            )
            from products p
            where p.id = %s
            """,
            (product_id,),
        )
        row = cur.fetchone()
        return row[0] if row else None


def fetch_reference_image_bytes(reference_image_url: str) -> bytes:
    """Reference photo lives at a public https URL -- either our own S3
    stored_url or, absent that, the manufacturer's own primary_image_url
    -- and no existing Lambda in this codebase reads an image back out of
    S3 directly (checked; only s3:ListBucket-for-orphan-cleanup precedent
    exists). A plain HTTP GET works identically for both URL shapes
    without needing to special-case which bucket/host it came from."""
    import requests

    response = requests.get(reference_image_url, timeout=30)
    response.raise_for_status()
    return response.content


def _reference_image_to_base64_png(raw_bytes: bytes) -> str:
    """Both Bedrock's Remove Background model and Gemini's image API
    require a base64-encoded image; re-encoding through Pillow (same
    library/version pin as image_processor's own requirements.txt)
    normalizes whatever format the source photo actually is (often JPEG
    from a manufacturer CDN) into PNG rather than trusting the source's
    own file extension."""
    import base64
    import io

    from PIL import Image

    image = Image.open(io.BytesIO(raw_bytes)).convert("RGB")
    buf = io.BytesIO()
    image.save(buf, format="PNG")
    return base64.b64encode(buf.getvalue()).decode("ascii")


def estimate_ball_frame_fill_ratio(raw_bytes: bytes):
    """REAL INCIDENT (2026-09-12, Al): screenshots of a real generated
    product_shot alongside its true reference photo, measured directly
    (bounding box of the green logo outline vs. bounding box of the
    ball's own silhouette, in this sandbox, via Pillow) showed the logo
    occupying ~46% of the ball's width in the reference photo but ~62%
    in the generated image -- a real, ~1.34x relative enlargement, not
    just something that looked subjectively "off." This is the same
    failure mode as the 2026-09-06 and 2026-09-07 incidents documented
    on build_gemini_scene_prompt, recurring despite two prior rounds of
    progressively stronger wording in that prompt telling Gemini not to
    resize the logo. A third round of purely-worded "don't do that" is
    unlikely to move the needle much further on its own -- Al's own
    call, when offered a choice between another wording attempt, a
    return to a masked/composite pipeline (rejected twice before for
    looking pasted-in, see migration 025's history), or just living with
    it: try one more, but a MECHANICAL one this time. The theory: models
    resist shrinking fine text/graphics proportionally with their
    carrier object because doing so would make the text less legible --
    they have an implicit bias toward keeping printed detail "readable,"
    which fights against literal proportional scaling. product_shot asks
    Gemini to re-render the ball SMALLER than it appears in most
    manufacturer catalog photos (which tend to crop tight, ball filling
    most of the frame) to hit the 60-65%-of-frame spec below -- exactly
    the situation where that legibility bias would show up as a
    disproportionately large logo.

    This function turns that theory into a number instead of another
    adjective: a best-effort measurement of how much of the REFERENCE
    photo's frame the ball itself already occupies, so build_gemini_
    scene_prompt (product_shot only) can tell Gemini the exact scale
    factor being asked for ("you're rendering this ~1.3x smaller than
    the reference -- shrink the logo by that same 1.3x") rather than a
    vague "keep the same proportion" the model has already shown it
    won't reliably honor. Deliberately does NOT attempt to detect the
    logo itself -- unlike the incident's own green-outline analysis,
    logos vary in color/style across products and a fragile per-product
    color-based detector risks a confidently wrong measurement feeding
    a confidently wrong instruction into the prompt. Detecting just the
    BALL's own silhouette against its (near-always plain studio/white)
    background is a much more tractable, generic problem, and it's
    exactly the number needed to compute the scale factor.

    Pure Pillow (no numpy -- not a dependency of this Lambda and not
    worth adding for one best-effort measurement): estimate the
    background color from the four corner patches (a real product photo
    background is expected to be a uniform, unbranded backdrop there),
    bail out to None if the corners don't agree with each other (not a
    clean plain background this function can trust), then take the
    bounding box of every pixel that differs from that background color
    beyond a threshold -- that bounding box is the ball (plus whatever
    shadow/reflection touches the backdrop, which is fine; it's a soft
    prompt hint, not a measurement anything else depends on). Returns
    None on any failure or out-of-range result rather than raising --
    the caller (generate_article_image_candidates) treats None exactly
    like "couldn't measure it," and build_gemini_scene_prompt falls back
    to the pre-existing purely-worded instruction when it gets None,
    so a bad/unmeasurable reference photo never breaks generation, it
    just loses this one extra hint."""
    import io

    from PIL import Image, ImageChops

    try:
        image = Image.open(io.BytesIO(raw_bytes)).convert("RGB")
    except Exception:
        return None

    w, h = image.size
    if w < 20 or h < 20:
        return None

    # Downsample for speed -- exact pixel precision buys nothing for a
    # soft prompt hint, and this keeps the Pillow ops cheap even on a
    # full-resolution manufacturer photo.
    scale = 400 / max(w, h)
    if scale < 1:
        image = image.resize((max(1, round(w * scale)), max(1, round(h * scale))))
    sw, sh = image.size

    patch = max(2, min(sw, sh) // 20)
    corner_boxes = [
        (0, 0, patch, patch),
        (sw - patch, 0, sw, patch),
        (0, sh - patch, patch, sh),
        (sw - patch, sh - patch, sw, sh),
    ]
    # Each corner's average color, via Pillow's own box-filter resize
    # down to a single pixel -- cheaper and less noise-prone than
    # averaging raw pixel values by hand.
    corner_colors = [image.crop(box).resize((1, 1)).getpixel((0, 0)) for box in corner_boxes]
    for channel in range(3):
        values = [c[channel] for c in corner_colors]
        if max(values) - min(values) > 30:
            # Corners disagree -- not a clean plain background this
            # function can trust as "everything else is the ball."
            return None
    bg_color = tuple(sum(c[ch] for c in corner_colors) // 4 for ch in range(3))

    bg_layer = Image.new("RGB", (sw, sh), bg_color)
    diff = ImageChops.difference(image, bg_layer)
    diff_r, diff_g, diff_b = diff.split()
    # Max across channels, not luminance -- a color-only difference from
    # the background (common with a colored ball against a neutral
    # backdrop) shouldn't get diluted the way converting straight to
    # grayscale would dilute it.
    combined = ImageChops.lighter(ImageChops.lighter(diff_r, diff_g), diff_b)
    mask = combined.point(lambda p: 255 if p > 30 else 0)
    bbox = mask.getbbox()
    if not bbox:
        return None

    x0, y0, x1, y1 = bbox
    shorter_dim = min(sw, sh)
    if shorter_dim <= 0:
        return None
    fill_ratio = max(x1 - x0, y1 - y0) / shorter_dim
    # Sanity bounds: near-zero means the "difference from background"
    # threshold caught noise, not a ball; near-1 means either the ball
    # fills essentially the whole frame edge-to-edge (unlikely for a
    # real catalog photo, more likely a background this function failed
    # to recognize as background) -- either way, not a number worth
    # trusting enough to put in a prompt.
    if fill_ratio < 0.15 or fill_ratio > 0.98:
        return None
    return round(fill_ratio, 3)


# classify_factory_finish's keyword list and grit threshold -- deliberately
# duplicated from admin_api/service.py's own copy rather than shared as a
# package import (this project's established convention across Lambda
# boundaries -- see e.g. get_requests_session being reimplemented in every
# backfill script). Keep the two in sync by hand if either ever changes;
# see admin_api/service.py's classify_factory_finish docstring and
# migration 035's header comment for the full research writeup behind
# these values.
# "LSP" = Motiv's laser scan polished (runbook 6gh; see admin_api's copy).
_FINISH_POLISH_KEYWORDS_RE = re.compile(r"polish|compound|shine|buff|\bLSP\b", re.IGNORECASE)


def classify_factory_finish(raw_finish: str) -> str:
    """Local duplicate of admin_api.service.classify_factory_finish --
    buckets a raw products.factory_finish string into 'dull' (sanded) or
    'polished' (no 'satin' since runbook 6gh), or returns None if there's nothing to classify. Used only
    to build a supporting-context hint for Gemini alongside the reference
    photo (see build_gemini_scene_prompt's own finish-preservation clause)
    -- never as a replacement for looking at the actual photo, per Al's
    explicit caution that different manufacturers' finishing processes
    "could be mapped as similar but they are not 100% the same.\""""
    if not raw_finish or not raw_finish.strip():
        return None

    if _FINISH_POLISH_KEYWORDS_RE.search(raw_finish):
        return "polished"

    grit_numbers = [int(n) for n in re.findall(r"\d{3,5}", raw_finish)]
    if not grit_numbers:
        return None

    return "dull"


def _resolve_visual_context(article: dict) -> str:
    """Shared fallback chain used by every image prompt builder below
    (Stability's background-only prompt and Gemini's integrated scene
    prompt alike): article's own visual_theme FIRST -- the field the
    article-generation model itself derived from the product's own name/
    branding (build_article_prompt's optional ask), per Al's explicit
    "background driven by the ball's name" answer -- falling back to
    performance_summary, then hook, if visual_theme came back empty (it's
    an OPTIONAL field -- see parse_article_json/_REQUIRED_ARTICLE_KEYS).
    Capped at 300 chars, same budget every version of this prompt-building
    code has used."""
    theme = (article.get("visual_theme") or "").strip()
    context = theme or (article.get("performance_summary") or article.get("hook") or "").strip()
    return context[:300]


def call_bedrock_remove_background(bedrock_removebg_client, model_id: str, reference_image_b64: str) -> bytes:
    """Bedrock's Stability AI "Remove Background" model -- a segmentation
    cutout, not a diffusion regeneration: the ball's own pixels are
    carried straight through untouched, only the background around it is
    stripped to transparent (alpha channel), so the returned PNG can be
    pasted onto a new background later (composite_ball_on_background)
    without ever having regenerated the ball itself. Revived in v4 for
    the one Stability/composite candidate per shot (see this module's own
    docstring). bedrock_removebg_client is a bedrock-runtime client scoped
    to DEFAULT_BEDROCK_REMOVE_BG_REGION (us-east-1), a THIRD Region
    distinct from both the text model's own bedrock_client and the
    background-generation client below -- see this module's docstring for
    why."""
    import base64

    body = json.dumps({
        "image": reference_image_b64,
        "output_format": "png",
    })
    response = bedrock_removebg_client.invoke_model(modelId=model_id, contentType="application/json",
                                                      accept="application/json", body=body)
    payload = json.loads(response["body"].read())
    finish_reasons = [r for r in (payload.get("finish_reasons") or []) if r]
    if finish_reasons:
        raise RuntimeError(f"Remove Background returned a non-null finish reason: {finish_reasons}")
    images = payload.get("images") or []
    if not images:
        raise RuntimeError("Remove Background response contained no images")
    return base64.b64decode(images[0])


def build_background_prompts(product: dict, article: dict) -> dict:
    """Two short, literal BACKGROUND-only scene-description prompts for
    Stable Diffusion 3.5 Large's plain text-to-image mode -- for the ONE
    Stability/composite candidate per shot (revived in v4; see this
    module's own docstring). Grounded in _resolve_visual_context
    (visual_theme first, per Al's "background driven by the ball's name"
    answer). Deliberately never describes the ball itself, or even
    mentions "bowling ball" as a positive element -- the ball is composited
    in afterward from the real, untouched cutout (see composite_ball_on_
    background), not generated, so describing one here would risk the
    model painting a second, different-looking ball into the scene that
    then gets pasted over (or peeks out from behind) the real one.
    _BACKGROUND_NEGATIVE_PROMPT reinforces that same "no ball" instruction
    as a negative_prompt too, for the same reason."""
    context = _resolve_visual_context(article)

    action_prompt = (
        "Empty bowling alley lane viewed down its length toward the pins, "
        "editorial sports-photography lighting, subtle motion-blurred lane arrows, "
        "dramatic side lighting, shallow depth of field, pins softly visible in the "
        "distance, polished wood lane surface, no bowling ball, no product, no "
        "people, no hands, no text, no logos, no watermark."
    )
    product_prompt = (
        "Elevated studio product-photography backdrop, reflective dark surface, "
        "soft dramatic rim lighting, premium catalog-photography style, clean "
        "gradient background, no bowling ball, no product, no people, no hands, "
        "no text, no logos, no watermark."
    )
    if context:
        action_prompt += f" Scene should evoke: {context}"
        product_prompt += f" Scene should evoke: {context}"

    return {"action_shot": action_prompt, "product_shot": product_prompt}


_BACKGROUND_NEGATIVE_PROMPT = (
    "bowling ball, product, sports equipment, text, watermark, logo, signature, "
    "people, hands, blurry, low quality"
)


def call_bedrock_generate_background(bedrock_image_client, model_id: str, prompt: str,
                                      aspect_ratio: str, seed: int = None) -> bytes:
    """Stable Diffusion 3.5 Large's plain TEXT-to-image mode -- no
    reference image, generating the background scene alone (see
    build_background_prompts for why the ball itself is deliberately
    absent from the prompt). aspect_ratio is a text-to-image-only
    parameter on this model (silently ignored in image-to-image mode) --
    this is Al's "specific aspect ratio" ask, set per-variant by the
    caller (see _VARIANT_ASPECT_RATIOS). seed is optional (Stability
    defaults to a random seed when omitted/0) -- passed through and
    recorded on the resulting candidate row so a specific-looking result
    can be reproduced or deliberately avoided on a future regenerate,
    even though v4 only ever requests ONE Stability candidate per shot
    today (see NUM_STABILITY_CANDIDATES_PER_VARIANT). bedrock_image_client
    is scoped to DEFAULT_BEDROCK_IMAGE_REGION (us-west-2) -- see this
    module's docstring for why that's a different Region from both the
    text model's own bedrock_client and the remove-background client
    above."""
    import base64

    body = {
        "prompt": prompt,
        "mode": "text-to-image",
        "aspect_ratio": aspect_ratio,
        "negative_prompt": _BACKGROUND_NEGATIVE_PROMPT,
        "output_format": "png",
    }
    if seed:
        body["seed"] = seed
    response = bedrock_image_client.invoke_model(modelId=model_id, contentType="application/json",
                                                   accept="application/json", body=json.dumps(body))
    payload = json.loads(response["body"].read())
    finish_reasons = [r for r in (payload.get("finish_reasons") or []) if r]
    if finish_reasons:
        raise RuntimeError(f"Stable Diffusion returned a non-null finish reason: {finish_reasons}")
    images = payload.get("images") or []
    if not images:
        raise RuntimeError("Stable Diffusion response contained no images")
    return base64.b64decode(images[0])


def composite_ball_on_background(cutout_png_bytes: bytes, background_png_bytes: bytes) -> bytes:
    """Pastes the untouched ball cutout (RGBA, transparent background,
    produced by call_bedrock_remove_background straight off the
    product's real photo) onto the freshly text-to-image-generated
    background (call_bedrock_generate_background) using plain Pillow
    alpha compositing -- NOT a second diffusion pass, so the ball's own
    pixels are pasted through byte-for-byte from the cutout and are never
    regenerated a second time. Revived in v4 for the one Stability/
    composite candidate per shot -- kept unchanged from v2's own version;
    the complaint that killed v3 was about the img2img mechanism
    replacing this pipeline entirely, not about this function's own
    output quality specifically.

    The cutout is first cropped to its own opaque bounding box (Remove
    Background can leave an inconsistent amount of transparent margin
    around the subject) so its visible size scales predictably, then
    resized to occupy a fixed fraction of the background's shorter side
    and pasted slightly below center -- standard hero-product-shot
    grounding. A soft, blurred shadow ellipse is drawn on its own layer
    UNDER the cutout paste purely for visual grounding; it never risks
    obscuring the ball's own pixels since it's composited first, then the
    untouched cutout goes on top of it.

    target_size's fraction was bumped from 0.62 to 0.82 (2026-09-04, Al's
    "make sure the ball is larger and more prominent" ask) -- the ball is
    the product being sold, so it should read as the clear hero subject
    at a glance, not a small accent within the scene."""
    import io

    from PIL import Image, ImageDraw, ImageFilter

    background = Image.open(io.BytesIO(background_png_bytes)).convert("RGBA")
    cutout = Image.open(io.BytesIO(cutout_png_bytes)).convert("RGBA")

    bg_w, bg_h = background.size

    bbox = cutout.getbbox()
    if bbox:
        cutout = cutout.crop(bbox)

    target_size = int(min(bg_w, bg_h) * 0.82)
    cutout_w, cutout_h = cutout.size
    scale = target_size / max(cutout_w, cutout_h, 1)
    new_size = (max(1, int(cutout_w * scale)), max(1, int(cutout_h * scale)))
    cutout = cutout.resize(new_size, Image.LANCZOS)

    paste_x = (bg_w - new_size[0]) // 2
    paste_y = int(bg_h * 0.58) - new_size[1] // 2

    shadow_layer = Image.new("RGBA", background.size, (0, 0, 0, 0))
    shadow_draw = ImageDraw.Draw(shadow_layer)
    shadow_w = int(new_size[0] * 0.8)
    shadow_h = max(8, int(new_size[1] * 0.18))
    shadow_x = paste_x + (new_size[0] - shadow_w) // 2
    shadow_y = paste_y + new_size[1] - shadow_h // 2
    shadow_draw.ellipse(
        [shadow_x, shadow_y, shadow_x + shadow_w, shadow_y + shadow_h],
        fill=(0, 0, 0, 110),
    )
    shadow_layer = shadow_layer.filter(ImageFilter.GaussianBlur(radius=max(4, shadow_h // 3)))

    composite = Image.alpha_composite(background, shadow_layer)
    composite.alpha_composite(cutout, dest=(paste_x, paste_y))

    buf = io.BytesIO()
    composite.convert("RGB").save(buf, format="PNG")
    return buf.getvalue()


def build_gemini_scene_prompt(product: dict, article: dict, variant: str,
                               source_ball_fill_ratio=None, feed_square: bool = False) -> str:
    """The single integrated prompt Gemini gets, per variant -- unlike
    Stability's split "cutout here, background prompt there" approach,
    Gemini does the placement AND generation in one call, so the prompt
    has to say BOTH what scene to create and that the reference ball must
    be carried through unchanged. Mirrors the exact shape of the prompt
    that produced the yeri.ai reference result Al sent ("generate a scene
    depicting a Fallout environment and then place the ball in the
    reference image into that scene, match the color scheme of the
    reference image") -- grounded in _resolve_visual_context (visual_
    theme first) rather than a hardcoded "Fallout", since the theme has
    to be product-specific, not that one example.

    REAL INCIDENT (2026-09-06, Al): after the v5 switch to Gemini 3 Pro
    Image (DEFAULT_GEMINI_IMAGE_MODEL_ID) and Stability being disabled by
    default (see ENABLE_STABILITY_CANDIDATES), Al reported images
    "drifting" toward literal bowling-venue photography -- a human hand/
    arm and legs mid-delivery, bowling shoes, pins scattered mid-frame --
    versus the themed-backdrop-only hero shots this was designed to
    produce. Two side-by-side examples he sent, same product, same
    prompt shape: one a clean neon/sci-fi lane BACKDROP with the ball as
    the sole subject (what he wants), the other a photograph of someone
    mid-throw with the ball incidental in the foreground (what he
    doesn't). Root cause: this prompt's "dynamic editorial action/
    lifestyle photograph" framing has NEVER excluded people/pins/a bowler
    -- that instruction only ever existed on the Stability path's own
    build_background_prompts (explicit "no people, no hands" in both the
    prompt and its negative_prompt). That gap was invisible while
    Stability's candidate (with its own ban) was still in the mix, and
    Gemini 2.5 Flash Image apparently defaulted to a themed-backdrop
    reading of "action/lifestyle photograph" more often than Gemini 3 Pro
    Image does -- but the underlying gap in THIS prompt predates both of
    those changes. Al's own framing: a lane/alley-style backdrop is fine
    when the theme calls for it, but no person, hands, bowling shoes, or
    pins anywhere in frame -- "all are hallucinations that just feel
    phony." Fixed by adding an explicit exclusion list below, the same
    posture the Stability path already had.

    REAL INCIDENT (2026-09-06, Al): "im seeing a small drift in the ai
    images for articles. the ball images are starting to be changed.
    mainly the logos are being enlarged so that they are no longer
    proportial to how they are designed to be by the manufacturer...
    the balls can be rotated and just about anything else but the logos
    can not be resized on the ball." A different failure mode from the
    people/venue drift above and the visual_theme drift in migration
    029 -- this one is Gemini subtly re-drawing the ball's printed
    logo/graphics at a larger scale relative to the ball's own surface
    each time it regenerates the ball into a new scene, rather than
    treating the logo as a fixed, rigid part of the physical object
    being photographed. The old "keep the ball itself completely
    unchanged... only change what's around it" instruction said WHAT
    had to stay the same (colors, pattern, logo/text) but never said
    logo SIZE relative to the ball's surface was itself a hard
    constraint -- and "the ball large and prominent, filling a
    substantial portion of the frame" (a camera-distance/zoom
    instruction) was apparently bleeding into the model enlarging the
    logo along with the ball's on-screen size, rather than just zooming
    the whole rigid object in. Fixed by adding an explicit, standalone
    instruction that separates the two: the ball's on-screen SIZE (how
    much of the frame it fills, via camera distance) can change, and the
    ball can be rotated/tilted to any angle, but the logo/graphics must
    always occupy the exact same PROPORTION of the ball's own surface
    that they do in the reference image -- scaling rigidly with the ball
    as one object, never independently enlarged, shrunk, or restyled.

    REAL INCIDENT, follow-up (2026-09-07, Al): "the ai image drift i just
    went over is still there for the product shot images. The logo on
    the balls is being skewed and in most cases made larger and not
    maintaining the original proportions. for that image can we make
    sure the bowling balls is a uniform size. when it is changing size
    it doesn't look good on the learn site along side all the other
    balls. also the theme concept isn't working as well as it could be.
    for instance a 'black widow' ball has no spider elements at all in
    the background. and a black venom ball with a snake on it is just
    plain jane and not much of a them in the images." Three distinct
    findings, all specific to product_shot (or, for the third, worse on
    product_shot because that variant's images are the ones actually
    shown side by side -- see ArticleCard.tsx's product_shot_image_url
    preference, task #452-455):

    1. Logo drift persisting despite the fix above, product_shot only.
    Suspected contributor: product_shot's own framing said "shot
    close-up so the ball is large and prominent in the frame" -- an
    extreme, tightly-cropped zoom gives Gemini's img2img far more
    canvas area to regenerate at high fidelity per unit of the ball's
    actual reference-image detail, which plausibly amplifies exactly
    the kind of fine-detail (logo) re-drawing the first fix targeted.
    action_shot's framing never asked for a "close-up" the same way, and
    Al's report is specific to product_shot -- consistent with this
    theory, though not provable from this sandbox (no real Gemini
    invocations reachable here). Addressed as a side effect of fix #2
    below (a less extreme, fixed camera distance for product_shot),
    plus the logo-proportion instruction itself is now explicitly framing-
    independent ("this applies regardless of how the shot is framed")
    rather than referencing camera-distance variation, which no longer
    applies to product_shot once its size is fixed.

    2. Ball size inconsistency, product_shot only. Al: "make sure the
    bowling balls is a uniform size... it doesn't look good on the learn
    site along side all the other balls" -- the Learn site's article
    cards (ArticleCard.tsx) show many products' product_shot images side
    by side in a grid, so ball-to-frame ratio varying between products
    reads as visibly broken there in a way it wouldn't in an article
    detail page showing one image at a time. The old framing ("close-up
    so the ball is large and prominent") was a vague, non-numeric
    zoom instruction with no run-to-run consistency guarantee.
    product_shot's framing is now an explicit, numeric, catalog-photography
    spec (ball diameter ~60-65% of the frame's shorter dimension,
    centered, consistent margin) called out as identical for EVERY
    product, explicitly modeled on e-commerce listing photography
    (Amazon/Zappos-style) where exactly this consistency is the norm.
    action_shot is deliberately NOT made uniform -- Al's ask was scoped
    to product_shot specifically ("for THAT image"), and action_shot's
    whole point is a dynamic, varied hero composition.

    3. Theme concept underperforming -- weak or absent literal
    iconography. Al's own examples: "Black Widow" (a spider's name)
    produced no spider/web imagery at all; "Venom" (evokes a snake)
    came out "plain jane." Al's own framing, on seeing the first draft
    of this fix: "i don't know that we want that to be literalism just
    was suprised to not see spider webs in the black widow one for
    sure" -- a nudge that an obvious literal element shouldn't be
    skipped, NOT a hard rule that every theme must render literally
    (some names have no clean literal referent, and forcing one would
    produce worse, more literal-minded images). Addressed at both
    points a theme could get lost: the visual_theme field itself
    (generated by build_article_prompt, Bedrock/Claude) now calls out
    naming a concrete creature/object/symbol as a "strong, encouraged
    choice... not just a color palette or mood inspired by it" when the
    name evokes one, while explicitly saying a mood/color-only
    treatment is "a perfectly fine choice too... this isn't a rule to
    force a literal creature into every image, just a nudge not to
    leave an obvious one out." This prompt (the image-generation step)
    carries the same soft preference forward, independently, in case a
    well-written theme description still gets diluted by Gemini during
    generation.

    REAL INCIDENT (2026-09-11, Al): "it keeps adjusting the visual surface
    of the ball and adding shine and other alterations. it should just add
    the depth and realistic look it is doing now. but not add reflection
    unless the ball already has that. the surface preparation is part of
    the ball and should not be altered." A new drift mode, distinct from
    the logo-size/proportion drift fixed above: a bowling ball's surface
    finish (matte, dull, sanded, pearlized, glossy, etc.) is a deliberate
    manufacturing property -- the "surface preparation" -- controlled by
    the ball's box finish, exactly as fixed a physical fact about the ball
    as its color or logo. The lighting instruction below ("match the
    lighting and color grading... naturally, with a realistic contact
    shadow and ambient light on its surface") was written to seat the ball
    into its new scene, but Gemini was apparently over-applying it by
    adding glossy highlights/specular shine the reference photo doesn't
    actually have. Al's own line: the DEPTH and realism of how the new
    scene's light falls across the ball (shading, contact shadow, ambient
    occlusion) is correct and should stay; the ball's own reflectivity
    should not change -- a matte ball must stay matte, a ball that's
    already glossy/pearlized can keep that shine, but nothing should gain
    shine or reflections it didn't already have in the reference. Fixed by
    adding an explicit surface-finish preservation instruction alongside
    the existing color/pattern/logo one, distinguishing "new ambient
    lighting/shadow from the scene" (wanted) from "new reflectivity on the
    ball's own surface" (not wanted).

    REAL INCIDENT (2026-09-12, Al): "the logos on balls are getting
    changed again," with a real generated product_shot screenshot plus,
    moments later, the true reference photo for the same product for
    comparison. Measured directly (see estimate_ball_frame_fill_ratio's
    own docstring for the full writeup): the logo occupied ~46% of the
    ball's width in the reference photo, ~62% in the generated one -- a
    real ~1.34x relative enlargement, the same failure this docstring's
    2026-09-06 and 2026-09-07 incidents already targeted, recurring
    despite the "do not enlarge, shrink, stretch..." and "must scale and
    rotate together with it as one rigid, unmodified object" language
    already above. Offered Al three options: word the preservation
    instruction even more strongly again (a fourth round of the same
    category of fix that's had two prior rounds with only partial
    effect), revisit a masked/composite pipeline (rejected twice before,
    migration 025's history), or accept the current behavior. Al's call:
    one more prompt attempt, but this time backed by an actual
    measurement instead of another adjective -- see source_ball_
    fill_ratio (computed once per product by estimate_ball_frame_
    fill_ratio and threaded in from generate_article_image_candidates).
    When present (product_shot only -- action_shot has no fixed target
    ratio to compute against, see its own size_clause below), the scale
    factor between the reference photo's own ball-to-frame ratio and
    this shot's fixed 60-65% target is computed and stated to Gemini as
    an explicit number, alongside naming the suspected actual mechanism
    (a legibility bias that resists shrinking printed text/graphics
    proportionally with their carrier object) rather than only
    restating the "keep it the same" rule the model has already shown
    it won't reliably honor on its own.

    REAL INCIDENT (2026-09-13, Al): "we are starting to get non character
    humans, aka not vikings or similar. Also it took creative liberty on
    the logo on the ball," with a real generated action_shot attached (a
    polished dual-bowler marketing-style hero shot, neon motion trails,
    two photorealistic human figures mid-delivery) next to the actual
    product photo for comparison. Two distinct findings:

    1. The "no people" exclusion above (2026-09-06 incident) was still
    present verbatim in the prompt and still didn't hold for this
    product -- action_shot's own "dynamic hero shot conveying motion and
    energy" framing apparently pulls Gemini toward literal action/
    marketing photography (complete with photographed-looking human
    models) strongly enough to override a same-prompt exclusion buried
    ~600 words later. Asked Al directly whether the fix should ban EVERY
    human figure outright or only realistic/photographic ones (a themed,
    illustrated character -- his own example, "vikings" -- being a
    separate, sometimes-desired case tied to the visual_theme's literal-
    iconography preference above). Al's call: stylized/costumed
    characters that clearly belong to the theme's fantasy concept are
    fine; ordinary-looking, photographically-rendered people are not.
    Rewritten below to draw that exact line -- an explicit exception for
    a theme-appropriate illustrated/fantastical figure, carved out of an
    otherwise-unchanged blanket ban on realistic humans, bowling shoes,
    scoreboards, and pins -- rather than only re-emphasizing the same
    all-or-nothing wording that already failed once.

    2. Separate from any scale/size issue: Al's "creative liberty" framing
    describes the logo itself being redrawn in a different style (not just
    a different size) once the surrounding scene turns into an elaborate,
    professional-marketing-style composition -- consistent with a model
    that treats a highly stylized/dramatic hero scene as license to
    restyle everything in it, logo included, to match. The existing
    proportion/size instructions (2026-09-06/07/12 incidents above) never
    said anything about typography or artistic style, only size -- fixed
    by adding an explicit, standalone "reproduce as a faithful copy, do
    not re-typeset/re-style/embellish" instruction alongside them.

    REAL INCIDENT (2026-09-13, Al): "we are still changing the logos, this
    is the warning alert," with a real generated image attached: a ball
    with a hazard-triangle icon and the words "WARNING ALERT" printed
    directly on its surface in place of the manufacturer's actual logo,
    against a hazard-tape/warning-light backdrop. A new, distinct failure
    mode from every prior logo incident above (which were all about SIZE
    or STYLE drift of the real logo) -- here the model didn't distort the
    real logo at all, it substituted the visual_theme's own literal
    iconography (a warning/hazard motif, from the 2026-09-07 "literal
    iconography" preference above -- "make that element visible somewhere
    in the generated scene") directly onto the ball's surface as if it
    were the printed graphic. Root cause: that literal-iconography
    instruction only ever said the element should appear "in the
    generated scene," never explicitly excluding the ball's own surface
    as a place to put it, and the logo-fidelity instructions that follow
    never said the reverse either -- that nothing from the theme is
    allowed to occupy that space at all. With both instructions individually
    satisfiable by painting the theme's icon onto the ball (it IS "in the
    generated scene," and the model may not have registered that as
    altering the "logo" if it read the icon as new content rather than a
    modification of the existing one), the model found a literal
    interpretation neither instruction was written to rule out. Fixed by
    adding an explicit standalone clause immediately after the literal-
    iconography encouragement: that iconography belongs in the scene/
    environment around the ball ONLY, must never be painted or overlaid
    onto the ball's own surface, and must never replace, obscure, or be
    confused with the ball's actual printed logo -- the ball's surface is
    explicitly named as off-limits real estate for theme iconography,
    independent of the pre-existing "keep the logo unchanged" language
    that was never going to catch a case where the model wasn't trying to
    modify the logo, just add something new next to/over it.

    REAL INCIDENT (2026-09-13, Al): "still doing it to the logos," with a
    real generated product_shot of the "Evil Eye" ball attached, next to
    the true reference photo. The real logo is a shield containing a
    stylized eye icon, with "EVIL EYE" printed below it. The generated
    image kept that general layout (icon-in-a-shape above "EVIL EYE"
    text) but redrew the icon itself as an eye-outline containing a
    skull, in a different linework style, and reflowed the typography to
    match -- a different failure from the WARNING ALERT incident just
    above (an unrelated icon painted ONTO the ball) and from every SIZE/
    STYLE drift incident before it: here the model didn't add a foreign
    element next to the logo, it reinterpreted the logo's own content.
    Root cause: this ball's name ("Evil Eye") makes the visual_theme's
    literal-iconography instruction call for "an eye" as the scene's
    literal icon -- and the real logo ALSO already depicts an eye. The
    two prior fixes only ever told the model the theme's icon and the
    logo were different things that must not touch or be confused with
    each other; neither anticipated the case where they're the SAME kind
    of subject. Faced with an instruction to "make the eye visible" on a
    ball whose logo already IS an eye, the model apparently treated
    redrawing that already-present eye (in its own more dramatic style,
    with an added skull for "evil" flavor) as satisfying the instruction,
    rather than recognizing the logo's eye and the theme's eye as two
    unrelated graphics that both need to independently exist. Fixed by
    adding an explicit clause covering this exact collision case: even
    when the theme's icon shares a subject with something already in the
    logo, they remain unrelated graphics, redrawing/embellishing the
    logo's own icon in the theme's style is the same class of violation
    as replacing the logo outright, and the theme's icon must always be
    its own separate piece of scene artwork placed elsewhere in the
    frame."""
    context = _resolve_visual_context(article)
    scene_desc = context or "an elevated, premium studio scene"

    # See this function's own 2026-09-12 REAL INCIDENT note above and
    # estimate_ball_frame_fill_ratio's docstring for the full mechanism.
    # TARGET_PRODUCT_SHOT_BALL_FILL_RATIO is the midpoint of the 60-65%
    # catalog-framing spec in product_shot's own size_clause below --
    # kept as one named constant so the two stay in sync if that spec
    # ever changes.
    TARGET_PRODUCT_SHOT_BALL_FILL_RATIO = 0.625
    generic_scale_awareness = (
        " A common failure mode when the ball ends up smaller on-screen than it is "
        "in the reference photo: image models tend to keep printed text and "
        "graphics close to their original size anyway, so they stay easily "
        "legible -- this is exactly what causes a logo to look enlarged relative "
        "to the ball. Resist that bias. The logo must shrink by the same factor "
        "as the ball itself, even if that makes it noticeably smaller and less "
        "crisp or legible than in the reference -- a smaller, harder-to-read logo "
        "on a smaller ball is correct; a fully legible, full-size-looking logo on "
        "a smaller ball is the mistake to avoid."
    )
    # The announcement feed image (runbook 6dh) targets the same ~60% fill,
    # so it gets the same measured scale factor: asked for a big ball
    # without it, Gemini enlarged the logo with the ball (+37% on a live
    # Reckoning test) -- the exact failure this clause fixed for product_shot.
    if (variant == "product_shot" or feed_square) and source_ball_fill_ratio:
        scale_factor = TARGET_PRODUCT_SHOT_BALL_FILL_RATIO / source_ball_fill_ratio
        direction = "smaller" if scale_factor < 1 else "larger"
        scale_awareness_clause = (
            f" Measured directly from the reference photo: the ball itself fills "
            f"about {source_ball_fill_ratio * 100:.0f}% of that photo's own frame. "
            f"This shot asks you to render it filling about "
            f"{TARGET_PRODUCT_SHOT_BALL_FILL_RATIO * 100:.0f}% of the new frame -- "
            f"roughly {scale_factor:.2f}x {direction} than it appears in the "
            f"reference. Every printed feature on the ball's surface, especially "
            f"the logo, must scale by that exact same {scale_factor:.2f}x factor, "
            f"no more and no less." + generic_scale_awareness
        )
    else:
        scale_awareness_clause = generic_scale_awareness

    # REAL ASK (2026-09-12, Al): "are we capturing the finish for these
    # balls?" -- a direct follow-up to the surface-finish-preservation
    # clause below (2026-09-11 incident), asking whether anything more
    # specific than "match the reference photo" could be told to Gemini.
    # See classify_factory_finish's own docstring and migration 035's
    # header comment for the bucket definitions and the full research
    # writeup. This is supporting context ONLY, stated as such to Gemini:
    # per Al's explicit caution ("all manufactures use the same surfacing
    # pads or polishes... they could be mapped as similar but they are
    # not 100% the same"), the classification is deliberately named as
    # approximate, and the reference photo is named as the tiebreaker --
    # never a replacement for the existing "match the reference image
    # exactly" instruction, only a same-direction hint for cases where a
    # subtle sheen might otherwise be hard for the model to read from the
    # photo alone. Omitted entirely when there's nothing to classify
    # (unknown factory_finish) rather than stating a category that isn't
    # actually known.
    finish_category = classify_factory_finish(product.get("factory_finish"))
    # Runbook 6gh: said as 'sanded' with its grit, Al's and the
    # manufacturers' word, not the old dull/satin buckets.
    grit = max((int(n.replace(",", "")) for n in re.findall(r"\d{1,2},\d{3}|\d{3,5}", product.get("factory_finish") or "")),
               default=None)
    if finish_category == "polished":
        finish_described = "'polished' (a distinct polish/compound step producing real gloss)"
    else:
        finish_described = ("'sanded' (sanding alone, no separate polish step"
                            + (f", to {grit} grit)" if grit else ")"))
    if finish_category:
        finish_hint_clause = (
            f" As additional context (not a substitute for the reference photo "
            f"itself, which is always the final authority): this ball's factory "
            f"surface preparation is classified as {finish_described}, "
            "an approximate bucket derived from the manufacturer's own finish "
            "description and not a precise measurement -- different manufacturers' "
            "sanding pads and polishes are not all identical, so treat this as a "
            "loose sanity check on the sheen level, not a hard rule. "
            + (
                "This coverstock is also a pearl finish, which can look shinier "
                "than the factory-finish classification alone would suggest due to "
                "its mica-like additive -- some visible shimmer or sparkle beyond "
                "a plain sanded surface is expected and correct for a pearl "
                "ball, and should be preserved from the reference photo. "
                if product.get("coverstock_type") == "pearl"
                else ""
            )
        )
    else:
        finish_hint_clause = ""

    # REAL INCIDENT, follow-up (2026-09-13, Al): the 2026-09-13 rewrite
    # above (see this function's own docstring) carved out a "clearly
    # evokes a fantastical/mythical figure" exception, but Al kept
    # getting humans after the fix shipped -- both a fully photorealistic
    # one AND, separately, an illustrated/comic-style ordinary bowler
    # that isn't a Viking/knight/creature at all, just drawn instead of
    # photographed. Two root causes found: (a) this clause was buried
    # ~2,400 characters into the prompt, after the logo/finish/lighting
    # instructions, competing for attention exactly the way the original
    # 2026-09-06 all-or-nothing ban already did -- moved to right after
    # the opening framing sentence below, before anything else. (b) "the
    # scene concept clearly evokes a fantastical figure" is a soft,
    # subjective bar the model was applying far too loosely (treating an
    # illustrated art STYLE as satisfying it, independent of whether the
    # ball's own name actually names a mythical being) -- replaced with
    # an objective, name-level test: the exception only applies when the
    # ball's own name literally names a specific mythical/legendary being
    # (Viking, Knight, Dragon, Phoenix, and similar), matching the same
    # bar now given to the upstream visual_theme prompt in
    # build_article_prompt (see that function's own comment) so the two
    # prompts can't disagree with each other about whether a given ball
    # "deserves" a character. Also explicitly states that an illustrated/
    # comic/animated art style does NOT by itself satisfy the exception,
    # closing the specific loophole Al hit ("made a version that is
    # animated and called it good").
    human_exclusion_clause = (
        " This is a hero shot built around the ball, not a photograph or "
        "illustration of a person -- do not include any realistic, "
        "photographic-looking human being anywhere in the frame, even "
        "blurred or in the background: no real bowlers, athletes, or "
        "models, no bowling shoes, no scoreboards/monitors, and no bowling "
        "pins. The scene must never read as an actual photograph of "
        "someone in the act of bowling. The bar for the one narrow "
        "exception is intentionally high and objective, not a matter of "
        "interpretation: a human or humanoid figure may appear ONLY if "
        "the ball's own name (given above) unambiguously names a "
        "specific mythical, legendary, or fantastical being -- the word "
        "\"Viking\", \"Knight\", \"Dragon\", \"Phoenix\", or similar "
        "literally appearing in the name -- and even then it must read as "
        "an obviously stylized, illustrated, non-photorealistic figure "
        "belonging to that being's fantasy world, never an ordinary "
        "person, athlete, or bowler in real-world bowling attire, and "
        "never shown holding, throwing, or otherwise interacting with a "
        "bowling ball or standing on a bowling lane -- the ball itself is "
        "the only bowling-related subject in the frame. Rendering the "
        "scene in an illustrated, comic, or animated art style does NOT "
        "by itself satisfy this exception -- an illustrated ordinary "
        "bowler is still a banned human figure, just drawn instead of "
        "photographed. A name that merely evokes a mood, journey, or "
        "abstract concept (adventure, energy, infinity, momentum, and "
        "similar) does not clear this bar and must default to NO figures "
        "of any kind. The scene may still evoke a bowling lane or alley "
        "setting where the theme calls for it, but outside of that one "
        "narrow named-being exception it must read as an empty, stylized "
        "environment built around the ball. Photorealistic rendering "
        "applies to the ball and its environment, not to any named being "
        "present, which should look illustrated or fantastical by "
        "contrast rather than blending in as a real photographed person."
    )

    if variant == "action_shot" and feed_square:
        # Announcement feed image (runbook 6dh) -- Al: "lets keep the ball
        # large and more prominent". Replaces the action shot's "size may
        # vary" clause: appended at the END of the prompt instead, the ask
        # lost to that clause (live Reckoning test: ball 30% of the width).
        framing = "the hero of a square social-media feed image, large and prominent in the frame"
        size_clause = (
            "This is a SQUARE social-feed image: frame the shot so the ball's diameter fills about 55-65% of the "
            "frame width, centered or just below center and fully in frame. The themed scene surrounds and frames "
            "the ball -- never shrink the ball into a small object in a big space."
        )
    elif variant == "action_shot":
        framing = "a dynamic hero shot conveying motion and energy, with the ball large and prominent in the frame"
        size_clause = (
            "The ball's on-screen size may vary somewhat shot to shot with camera "
            "distance, in service of a dynamic, energetic composition."
        )
    else:
        framing = (
            "a standardized product-catalog photograph, not in motion: the ball "
            "centered in frame, photographed straight-on at a consistent, moderate "
            "camera distance"
        )
        size_clause = (
            "This is a CATALOG photograph, not a dramatic close-up: frame the shot "
            "so the ball's diameter fills approximately 60-65% of the frame's "
            "shorter dimension, centered, with even margin on all sides -- use "
            "this exact same relative size and framing in EVERY generated image "
            "for EVERY product, matching a professional e-commerce product-listing "
            "photography standard (think Amazon or Zappos product photos) rather "
            "than varying shot to shot. Many products' images are shown side by "
            "side on a listing page, so a ball that's noticeably larger or smaller "
            "in frame than the others looks broken there -- do not zoom in tighter "
            "or pull back further than this standard regardless of the ball's own "
            "color, size, or design."
        )

    return (
        f"Generate a scene depicting {scene_desc}, then place the exact bowling "
        f"ball shown in the reference image into that scene as {framing}. "
        f"{size_clause} The ball is the hero subject of the image -- clearly the "
        "focus of the shot, framed per the sizing instruction above rather than "
        f"small or distant within the scene.{human_exclusion_clause} If the scene concept above references "
        "a specific creature, object, or symbol (a spider and its web, a snake, "
        "flames, ice, machinery, a specific artifact, etc.), it's a strong, "
        "encouraged choice to make that element visible somewhere in the "
        "generated scene, not just implied through color grading or mood "
        "lighting -- don't leave an obvious one out. That's a preference, not a "
        "hard rule: a well-executed mood/color treatment of the concept is also "
        "a fine result. This creature, object, or symbol belongs in the SCENE or "
        "ENVIRONMENT around the ball only -- on a backdrop, in the lighting, as an "
        "environmental prop or set piece. It must never be painted, printed, or "
        "overlaid onto the ball's own surface, and it must never replace, "
        "obscure, merge with, or be mistaken for the ball's actual printed logo. "
        "The ball's surface carries only the manufacturer's real printed design, "
        "nothing else added -- treat the ball as off-limits real estate for any "
        "part of the theme's iconography, no matter how well it might seem to "
        "fit thematically. This holds even when the theme's own icon happens to "
        "depict the same general kind of subject as something already present in "
        "the ball's real logo (for example, a ball named for an eye, a skull, an "
        "animal, or similar, whose real printed logo already contains that exact "
        "kind of icon) -- the two are unrelated graphics, not the same thing "
        "satisfied twice. Redrawing the logo's own icon in the theme's style, "
        "adding thematic embellishments to it, or treating the logo's existing "
        "icon as if it already fulfills the \"place the theme's icon in the "
        "scene\" instruction are all forms of the same violation as replacing "
        "the logo outright -- resist the impulse to make the logo itself more "
        "thematically on-brand. The theme's icon, however similar in subject to "
        "the logo's, must be its own separate piece of scene/environment "
        "artwork placed elsewhere in the frame, and the logo must stay the "
        "unmodified reference-image graphic regardless of how thematically "
        "redundant that may seem. Keep the ball "
        "itself completely unchanged -- the same colors, surface pattern, and "
        "logo/text exactly as shown in the reference image -- only change what's "
        "around it. The ball's printed logo, graphics, and text must occupy "
        "exactly the same proportion of the ball's surface that they do in the "
        "reference image -- do not enlarge, shrink, stretch, or otherwise resize "
        "the logo relative to the ball. The ball may be rotated or tilted to any "
        "angle, but its logo and graphics must scale and rotate together with it "
        "as one rigid, unmodified object, matching the manufacturer's actual "
        "printed design exactly, never redrawn larger, bolder, or more prominent "
        "than the reference -- this applies regardless of how the shot is framed. "
        "Its exact typography, icon shape, colors, and artistic style must be "
        "reproduced as a faithful copy of the reference image -- do not re-typeset, "
        "re-style, embellish, or artistically reinterpret the logo to better match "
        "a more dramatic or stylized scene; it is a fixed printed graphic being "
        "carried over unchanged, not redesigned to fit the new composition."
        f"{scale_awareness_clause} "
        "Match the lighting and color grading of the new scene onto the ball "
        "naturally, with a realistic contact shadow and ambient light on its "
        "surface. However, do not alter the ball's own surface finish: the "
        "amount of shine, gloss, or reflectivity the ball's surface has is a "
        "fixed manufacturing property (its factory surface preparation), exactly "
        "like its color and logo, and must match the reference image exactly -- "
        "a matte or dull-finish ball must stay matte and dull, and a glossy or "
        "pearlized ball may keep the shine it already has, but do not add "
        "specular highlights, glossy sheen, or reflections beyond what the "
        "reference image's own finish shows. Only add the shading, ambient light "
        "falloff, and contact shadow needed to seat the ball naturally into the "
        "new environment -- that depth and realism is correct and should stay -- "
        "without making the ball itself look shinier or more reflective than it "
        f"actually is.{finish_hint_clause} High quality, no text overlays, no watermark."
    )


def mint_gemini_access_token(service_account_info: dict) -> str:
    """Mints a short-lived OAuth2 Bearer access token from a GCP service
    account's JSON key -- the actual mechanism behind Al's "Application
    Default Credentials" constraint on this AWS-hosted Lambda (see this
    module's own docstring's v5 section for why a literal ADC/metadata-
    server flow isn't reachable here, and why a service-account key is
    the substitute). Uses `google-auth` ONLY (google.oauth2.service_
    account + google.auth.transport.requests) -- deliberately NOT
    `google-cloud-aiplatform` or `google-genai`, both heavy protobuf/grpc-
    backed SDKs this project has consistently avoided (see this module's
    docstring). `google-auth` itself is pure Python plus `cryptography`,
    used here purely for its JWT-bearer OAuth2 token-exchange logic
    (build+sign a JWT with the service account's private key, exchange it
    at Google's token endpoint) -- `Credentials.refresh()` does that whole
    exchange in one call and leaves the resulting access token on
    `credentials.token`.

    Minted once per Lambda invocation (see handler()) and reused across
    every candidate that invocation generates -- Vertex AI access tokens
    are valid for ~1 hour, comfortably longer than one invocation's own
    runtime, so there's no need to mint a fresh token per call."""
    from google.auth.transport.requests import Request
    from google.oauth2 import service_account

    credentials = service_account.Credentials.from_service_account_info(
        service_account_info, scopes=[GEMINI_OAUTH_SCOPE],
    )
    credentials.refresh(Request())
    return credentials.token



# REAL INCIDENT (2026-09-04), part three: Al reported the product_shot
# (square, 1:1) article images "not coming through anymore" -- turned out
# to have nothing to do with the aspect ratio itself. CloudWatch showed
# every product_shot Gemini call failing with a plain `429 RESOURCE_
# EXHAUSTED` from Vertex AI, while action_shot calls for the same product
# succeeded. The two variants make IDENTICAL calls (same model, same
# reference image, same auth) except for aspect_ratio and one line of
# prompt text -- there is no per-value reason Vertex AI would treat "1:1"
# differently from "16:9". The real cause is ORDERING, not aspect ratio:
# generate_article_image_candidates used to run all NUM_GEMINI_CANDIDATES_
# PER_VARIANT action_shot calls, THEN all of product_shot's, back-to-back
# in one invocation -- 6 total Gemini calls per product as of v5 (up from
# 4 pre-v5, since NUM_GEMINI_CANDIDATES_PER_VARIANT went 2->3 the same
# time ENABLE_STABILITY_CANDIDATES went off). Whatever burst/per-minute
# quota Vertex AI enforces for this model, action_shot's 3 calls -- always
# going FIRST -- consume it, and product_shot's 3 calls -- always going
# SECOND, moments later -- reliably hit RESOURCE_EXHAUSTED with nothing
# left. Pre-v5 this was invisible because product_shot always had a
# guaranteed non-Gemini fallback (the Stability/composite candidate); v5
# removed that safety net at the same time it added more Gemini load,
# so a pre-existing quota-ordering problem became a total, deterministic
# "product_shot never works" outage.
#
# Fixed two ways, together: (1) call_gemini_for_image now goes through a
# retry-with-backoff session (get_gemini_requests_session) instead of a
# bare requests.post, so a transient 429 retries within the same call
# instead of failing outright -- same urllib3 Retry convention already
# used by scripts/backfill_core_ids.py's get_requests_session for the
# exact same "probably transient, safe to retry" class of error; (2)
# generate_article_image_candidates now INTERLEAVES the two variants'
# Gemini attempts (action_shot candidate #1, product_shot candidate #1,
# action_shot candidate #2, ...) instead of finishing one variant before
# starting the other, so if a hard quota ceiling still gets hit despite
# the retries, both variants share the shortfall instead of action_shot
# always winning and product_shot always losing.
GEMINI_RETRY_STATUS_FORCELIST = (429, 500, 502, 503, 504)
GEMINI_RETRY_TOTAL = 4
GEMINI_RETRY_BACKOFF_FACTOR = 2


def get_gemini_requests_session():
    """Builds a requests.Session with urllib3 Retry mounted for the
    "probably transient, safe to retry" status codes above -- backoff_
    factor=2 with urllib3's default formula (backoff_factor * 2^(retry_
    number - 1)) waits 2s/4s/8s/16s between the 4 attempts, long enough
    for a per-minute Vertex AI quota window to roll over on its own.
    Separate constants/function from scripts/backfill_core_ids.py's own
    get_requests_session (different module, different call site) but the
    same convention deliberately reused rather than invented fresh -- see
    the REAL INCIDENT comment above this function for why. A plain
    function (not cached/module-global) so tests can construct their own
    without needing to reset shared state between cases."""
    import requests
    from urllib3.util.retry import Retry

    session = requests.Session()
    retry = Retry(
        total=GEMINI_RETRY_TOTAL,
        backoff_factor=GEMINI_RETRY_BACKOFF_FACTOR,
        status_forcelist=GEMINI_RETRY_STATUS_FORCELIST,
        allowed_methods=("POST",),
        raise_on_status=False,  # let raise_for_status() below report the final failure, not urllib3's own exception shape
    )
    adapter = requests.adapters.HTTPAdapter(max_retries=retry)
    session.mount("https://", adapter)
    return session


def call_gemini_for_image(gemini_auth: dict, model_id: str, prompt: str,
                           reference_image_b64: str, aspect_ratio: str, session=None,
                           image_size: str = None, extra_reference_images_b64: list = None) -> bytes:
    """Google's Gemini 3 Pro Image, called via Vertex AI's own
    generateContent REST endpoint (NOT Bedrock, and NOT the Gemini
    Developer API v4 originally called -- see this module's own docstring
    for why v5 had to switch surfaces, not just auth headers). A plain
    requests.post, same "raw JSON body, no heavy SDK" style this module
    already uses for every Bedrock InvokeModel call, and the same style
    v4's own version of this function used against the Developer API --
    only the URL, model-id path shape, and auth header actually change
    here; the request body and response parsing are unchanged from v4,
    since Vertex AI's generateContent mirrors the Developer API's own
    shape almost exactly.

    gemini_auth is a dict with "access_token" (from mint_gemini_access_
    token), "project_id", and "region" (both from handler() -- see that
    function's own docstring) -- bundled into one dict rather than three
    separate parameters so this function's signature, and every caller
    threading it through, stays a single "auth bundle" argument, same
    shape v4's own single api_key argument had.

    IMPORTANT / REAL INCIDENT: this function's request/response shape was
    originally built from Google's own published REST examples and Vertex
    AI Gemini 3 Pro Image sample notebook, NOT verified against a live
    invocation -- and the first real invocation (2026-09-04) confirmed
    that caution was warranted: every call came back `400 Bad Request`.
    Fixed based on a closer read of Google's own REST curl examples, which
    consistently show TWO things this function's original body was
    missing: (1) `"role": "user"` on the content object -- the Developer
    API tolerates omitting it, Vertex AI's stricter proto-JSON validation
    apparently does not; (2) camelCase `inlineData`/`mimeType` on the
    OUTGOING request, not snake_case `inline_data`/`mime_type` -- Vertex
    AI's JSON schema is proto-JSON-mapped (camelCase by convention), and
    the snake_case shape was carried over unexamined from v4's own
    Developer-API version of this function, which itself was never
    verified live either. Response parsing below still defends BOTH
    casings for the INCOMING response, since that part of published
    examples was genuinely inconsistent -- only the outgoing request
    shape has been corrected. This fix has ALSO not yet been confirmed
    against a live call -- if you hit another 400, the response body is
    now logged (see except block below) so the actual Google-side error
    message is visible in CloudWatch instead of a bare HTTPError.

    session (optional, default None -> a fresh get_gemini_requests_
    session()) is a requests.Session with retry-with-backoff mounted for
    429/5xx -- see the REAL INCIDENT comment above get_gemini_requests_
    session for why this exists (product_shot candidates were being
    starved of Vertex AI's burst quota by action_shot's calls going
    first). Accepted as a parameter, not built unconditionally inside
    this function, so a caller generating many candidates in a loop (see
    generate_article_image_candidates) can share one session/connection
    pool across calls rather than building a fresh one each time, and so
    tests can inject a fake session instead of hitting the network."""
    import base64

    import requests

    if session is None:
        session = get_gemini_requests_session()

    region = gemini_auth["region"]
    # REAL INCIDENT (2026-09-04), part two: fixing the model id (see
    # DEFAULT_GEMINI_IMAGE_MODEL_ID) did NOT fix the 404 -- the id was
    # never the problem. Google's own official Vertex AI sample code for
    # this model uses location="global", and Vertex AI's "global"
    # location is not just a different `locations/` path segment, it
    # ALSO uses a different host: no per-Region subdomain prefix at all
    # (a regional call is `{region}-aiplatform.googleapis.com`; the
    # global endpoint is bare `aiplatform.googleapis.com`). The original
    # code always built the regional host shape, even when GEMINI_REGION
    # was "global" (which it wasn't yet, since DEFAULT_GEMINI_REGION was
    # "us-central1") -- so every call went to a regional endpoint that
    # (per the 404's own error message, which linked straight to Vertex
    # AI's locations doc) doesn't have Gemini 3 Pro Image published to it.
    # Handle both shapes explicitly rather than assuming one.
    host = "aiplatform.googleapis.com" if region == "global" else f"{region}-aiplatform.googleapis.com"
    url = (
        f"https://{host}/v1/projects/"
        f"{gemini_auth['project_id']}/locations/{region}/publishers/google/"
        f"models/{model_id}:generateContent"
    )
    body = {
        "contents": [{
            "role": "user",
            # reference_image_b64 is optional (migration 040): video
            # articles have no ball photo to anchor on, so their scenes
            # are text-to-image.
            "parts": [{"text": prompt}] + (
                [{"inlineData": {"mimeType": "image/png", "data": reference_image_b64}}]
                if reference_image_b64 else []
            ) + [
                # Runbook 6fv: a brand-art scene with several real balls
                # ("set a pro shop scene and put them on the counter")
                # passes every ball's photo. None for every existing caller.
                {"inlineData": {"mimeType": "image/png", "data": b}} for b in (extra_reference_images_b64 or [])
            ],
        }],
        "generationConfig": {
            "responseModalities": ["IMAGE"],
            # image_size (runbook 6fq): "2K" for brand-art heroes, which are
            # 1600 px wide -- the default 1K output would be upscaled.
            # Omitted (the default) for every existing caller.
            "imageConfig": {"aspectRatio": aspect_ratio, **({"imageSize": image_size} if image_size else {})},
        },
    }
    response = session.post(
        url, headers={"Authorization": f"Bearer {gemini_auth['access_token']}",
                      "Content-Type": "application/json"},
        json=body, timeout=60,
    )
    try:
        response.raise_for_status()
    except requests.exceptions.HTTPError:
        # Log the actual response body before re-raising -- raise_for_
        # status()'s own exception message doesn't include it, and
        # without this a real Google-side error (bad request shape,
        # disabled API, model not enabled for this project, etc.) is
        # invisible in CloudWatch, same blind spot that made the
        # 2026-09-04 incident above take an extra round trip to diagnose.
        logger.error("Vertex AI generateContent returned %s: %s", response.status_code, response.text)
        raise
    payload = response.json()

    candidates = payload.get("candidates") or []
    if not candidates:
        raise RuntimeError(f"Gemini response contained no candidates: {payload}")

    parts = ((candidates[0].get("content") or {}).get("parts")) or []
    for part in parts:
        inline = part.get("inlineData") or part.get("inline_data")
        if inline and inline.get("data"):
            return base64.b64decode(inline["data"])

    finish_reason = candidates[0].get("finishReason") or candidates[0].get("finish_reason")
    raise RuntimeError(f"Gemini response contained no image data (finishReason={finish_reason})")


def _new_image_generation_run_id() -> str:
    """Short random identifier, unique per call to generate_article_image_
    candidates, appended to every S3 key that invocation writes -- see
    that function's own REAL INCIDENT (2026-09-13) note for why. A plain
    module-level function (not `uuid.uuid4()` inlined at each call site)
    so tests can monkeypatch it to a fixed value and keep asserting exact
    key/URL strings -- the same established convention this module
    already uses for get_gemini_requests_session."""
    import uuid

    return uuid.uuid4().hex[:8]


def store_article_image(s3_client, bucket: str, product_id: str, name: str, png_bytes: bytes) -> dict:
    """Mirrors image_processor.upload_variants' exact key/URL convention
    -- raw https://{bucket}.s3.amazonaws.com/{key} PNG URLs on the same
    public-read IMAGE_BUCKET -- but under an "article-images/" prefix
    rather than image_processor's own "product-images/" prefix (see
    023_product_article_images.sql's header comment: these aren't a
    product's real photos and shouldn't be swept up in product_scraper's
    product-images/* orphan-cleanup listing). `name` is the full per-
    candidate filename stem (e.g. "action_shot_gemini_1_a1b2c3d4" or
    "product_shot_stability_a1b2c3d4" -- see generate_article_image_
    candidates' own REAL INCIDENT (2026-09-13) note for the trailing
    run-id piece), not just the bare variant -- v4 stores multiple
    candidates per variant (see 026_product_article_image_candidates.
    sql), so the un-suffixed "{variant}.png" key v1-v3 used would
    collide across candidates."""
    key = f"article-images/{product_id}/{name}.png"
    s3_client.put_object(Bucket=bucket, Key=key, Body=png_bytes, ContentType="image/png")
    return {"key": key, "url": f"https://{bucket}.s3.amazonaws.com/{key}"}


def generate_article_image_candidates(conn, bedrock_image_client, bedrock_removebg_client, gemini_auth: dict,
                                       s3_client, image_model_id: str, removebg_model_id: str,
                                       gemini_model_id: str, image_bucket: str,
                                       product: dict, article: dict,
                                       variants: tuple = ("action_shot", "product_shot"),
                                       logo_check_client=None) -> dict:
    """Best-effort, non-fatal: by the time this runs the article TEXT has
    already been generated successfully (see generate_article_for_
    product) -- an image failure here must never lose an otherwise-good
    article, so every failure path here logs and continues rather than
    raising. Returns {"action_shot": [...], "product_shot": [...]}, each
    a list of 0-3 candidate dicts ({"key", "url", "model_id", "seed"}),
    in the order they were generated (Gemini candidates first, then the
    Stability one, when ENABLE_STABILITY_CANDIDATES is on) --
    generate_article_for_product treats index 0 of each list as the
    auto-selected default (see that function's own docstring) and
    store_article_image_candidates persists the rest alongside it.

    v8 (2026-09-07): `variants` optionally narrows generation to a
    SUBSET of ("action_shot", "product_shot") -- Al: "missing some
    product shots still. can we add the ability to just generate a new
    product or action shot individually". Only the requested variant(s)
    run in each loop below (the reference-image fetch and, when
    applicable, the shared cutout are still done at most once regardless
    of how many variants are requested, since both are variant-agnostic
    and there's no reason to skip that sharing just because the caller
    only wants one shot). The returned dict simply omits keys for any
    variant not in `variants` -- store_article_image_candidates and the
    images-dict-building loop in generate_article_for_product both
    already treat a variant missing from candidates_by_variant as "no
    new candidates, keep whatever exists," which is exactly the desired
    single-variant behavior with no changes needed in either of those.

    v4 (see this module's own docstring for the full v1-v4 history): the
    product's real reference photo is fetched ONCE and reused across
    every candidate. Per variant, up to NUM_GEMINI_CANDIDATES_PER_VARIANT
    Gemini candidates run first, each fully independent (its own
    try/except) since Gemini needs nothing but the raw reference photo --
    no cutout, no separate background generation. GEMINI candidates use
    the SAME prompt for every call except non-first calls get a
    "distinct alternate/further-distinct composition" suffix appended --
    Gemini's image model does not expose a reliable/reproducible seed
    parameter (confirmed via research, not assumed), so there is no seed
    to vary the way Stability candidates can; this suffix plus the
    model's own inherent generation stochasticity is what produces
    different-looking results instead of near-identical ones.

    v5 (see this module's own docstring): with ENABLE_STABILITY_
    CANDIDATES = False (the current default -- Al: "they will never be
    better than the gemini images"), the Stability/composite step below
    -- and the Remove Background call that feeds it -- are both skipped
    entirely, since nothing else here needs the cutout. Flipping that
    flag back to True restores the v4 behavior unchanged: the Stability/
    composite candidate runs ONCE per variant afterward, needing the
    shared cutout (Remove Background, computed once for both variants --
    a cutout failure skips the Stability candidate for BOTH variants,
    since there's no ball to composite into either one without it, but
    does NOT affect the Gemini candidates, which never depended on the
    cutout in the first place).

    v6 (2026-09-04) REAL INCIDENT: Al reported product_shot images "not
    coming through anymore" -- CloudWatch confirmed every product_shot
    Gemini call was failing with a plain Vertex AI `429 RESOURCE_
    EXHAUSTED`, while action_shot succeeded every time. The bug was never
    the aspect ratio -- it was that this function used to finish ALL of
    action_shot's NUM_GEMINI_CANDIDATES_PER_VARIANT attempts before
    starting product_shot's, so action_shot (always first) consumed
    whatever burst quota Vertex AI enforces and product_shot (always
    second, moments later) reliably found none left. See call_gemini_
    for_image's own "REAL INCIDENT, part three" comment for the full
    writeup. Fixed by (1) threading one shared, retry-with-backoff
    session (get_gemini_requests_session) through every Gemini call in
    this function instead of a bare requests.post per call, so a
    transient 429 retries in place; and (2) INTERLEAVING the two
    variants' Gemini attempts below (action_shot #1, product_shot #1,
    action_shot #2, ...) instead of finishing one variant before
    starting the other, so a hard quota ceiling -- if the retries still
    don't clear it -- gets shared instead of always falling entirely on
    whichever variant happens to run second."""
    reference_url = fetch_reference_image_url(conn, product["id"])
    if not reference_url:
        logger.info("No reference image available for product_id=%s, skipping article images", product["id"])
        return {}

    try:
        reference_bytes = fetch_reference_image_bytes(reference_url)
        reference_b64 = _reference_image_to_base64_png(reference_bytes)
    except Exception:
        logger.exception("Failed to fetch/prepare reference image for product_id=%s", product["id"])
        return {}

    # 2026-09-12 REAL INCIDENT fix (see build_gemini_scene_prompt's own
    # docstring): best-effort only -- a measurement failure here must
    # never abort image generation, it just means build_gemini_scene_
    # prompt falls back to its pre-existing, purely-worded instruction
    # for this product instead of the newer measured-scale-factor one.
    try:
        source_ball_fill_ratio = estimate_ball_frame_fill_ratio(reference_bytes)
    except Exception:
        logger.exception("Failed to estimate ball frame-fill ratio for product_id=%s -- continuing without it",
                          product["id"])
        source_ball_fill_ratio = None

    cutout_png_bytes = None
    if ENABLE_STABILITY_CANDIDATES:
        try:
            cutout_png_bytes = call_bedrock_remove_background(
                bedrock_removebg_client, removebg_model_id, reference_b64,
            )
        except Exception:
            logger.exception(
                "Failed to remove background from reference image for product_id=%s -- the Stability/composite "
                "candidate will be skipped for both variants (Gemini candidates are unaffected)", product["id"],
            )

    # Only computed when the Stability path can actually use it -- pure
    # string-building, no API call, but no reason to do even that when
    # ENABLE_STABILITY_CANDIDATES is off.
    background_prompts = build_background_prompts(product, article) if ENABLE_STABILITY_CANDIDATES else {}

    # v6: one shared session (retry-with-backoff mounted, see get_gemini_
    # requests_session) reused across every Gemini call this invocation
    # makes for this product, both for connection-pooling and so a 429
    # retry's own backoff wait is the ONLY extra delay -- no reason to
    # build a fresh Session (and a fresh urllib3 Retry/adapter) per call.
    gemini_session = get_gemini_requests_session()

    # REAL INCIDENT (2026-09-13, Al): "and we are still seeing multiple
    # of the same images," with a real admin-spa screenshot showing an
    # already-selected product_shot candidate and a brand-new "Use this
    # one" candidate as pixel-identical images. Root cause: every S3 key
    # this function writes was fully deterministic and stateless across
    # runs -- f"{variant}_gemini_{i + 1}" always produces the exact same
    # three keys (article-images/{product_id}/action_shot_gemini_1.png,
    # _2.png, _3.png) no matter how many prior runs already generated
    # images for this product. For a LOCKED variant (store_article_image_
    # candidates deliberately leaves the old, currently-selected DB row
    # untouched on a regenerate -- see that function's own docstring),
    # this meant a regenerate's fresh put_object calls silently
    # overwrote the S3 OBJECT BYTES behind the old row's still-unchanged
    # image_key/image_url in place. The old row's DB fields never
    # changed, but the pixels they point to did -- and the new run then
    # inserted its own rows referencing those exact same now-shared keys/
    # URLs, so two (or three) product_article_image_candidates rows ended
    # up pointing at byte-identical content. This is worse than a mere
    # display bug: the actual live/selected image's rendered content
    # could silently change on a regenerate with no admin approval at
    # all, which is precisely what locked_variants (2026-09-06, "never
    # remove the existing ones") was built to prevent -- overwriting the
    # bytes in place is functionally the same violation as replacing the
    # row. Fixed by giving every call to this function its own random
    # run_id (_new_image_generation_run_id), appended to every S3 key it
    # writes this run -- Gemini and Stability candidates alike -- so a
    # regenerate can never reuse a key any previous run (locked or not)
    # already wrote to, regardless of how many candidates already exist
    # for that variant.
    run_id = _new_image_generation_run_id()

    # Logo size reference (runbook 6dg): measured once on the official photo.
    detect = gemini_detect_call(gemini_auth, gemini_session) if logo_check_client is not None else None
    reference_ratio = logo_width_ratio(reference_bytes, detect) if detect else None

    results = {variant: [] for variant in variants}

    # v6: interleaved (action_shot #1, product_shot #1, action_shot #2,
    # ...) rather than looping each variant to completion before starting
    # the other -- see this function's own "v6 REAL INCIDENT" docstring
    # section for why. i is the same 0-based "candidate index" used for
    # both the S3 key suffix and the prompt-variation suffix below.
    # v8: only iterates the requested `variants` subset -- with both
    # requested (the default) this is unchanged from v6/v7.
    for i in range(NUM_GEMINI_CANDIDATES_PER_VARIANT):
        for variant in variants:
            aspect_ratio = _VARIANT_ASPECT_RATIOS[variant]
            # Ball size range (runbook 6dk): product shots only -- action
            # shots' size deliberately varies with the composition.
            ball_range = PRODUCT_SHOT_BALL_RANGE if variant == "product_shot" else (None, None)
            try:
                prompt = build_gemini_scene_prompt(product, article, variant,
                                                    source_ball_fill_ratio=source_ball_fill_ratio)
                if i == 1:
                    prompt += " (Generate a distinct alternate composition/angle from the previous attempt.)"
                elif i > 1:
                    prompt += (
                        f" (Generate composition/angle #{i + 1}, distinctly different from all "
                        "previous attempts.)"
                    )
                png_bytes = call_gemini_for_image(gemini_auth, gemini_model_id, prompt, reference_b64, aspect_ratio,
                                                   session=gemini_session)
                # Logo check (runbook 6df -- Al: "add it to articles too",
                # after an announcement image came back with a redrawn
                # Hammer logo, 6de). A candidate whose logo doesn't match
                # the official photo gets ONE re-make; if that's wrong too
                # it's left out, so a changed logo can never be the
                # auto-selected image or one of Al's choices.
                if logo_check_client is not None:
                    same, note = check_logo_matches(reference_bytes, png_bytes, logo_check_client)
                    if same:
                        same, note = logo_size_ok(reference_ratio, png_bytes, detect, *ball_range)
                    if not same:
                        logger.info("article %s candidate #%d for %s changed the logo (%s) -- re-making once",
                                    variant, i + 1, product["id"], note)
                        png_bytes = call_gemini_for_image(gemini_auth, gemini_model_id, prompt, reference_b64,
                                                           aspect_ratio, session=gemini_session)
                        same, note = check_logo_matches(reference_bytes, png_bytes, logo_check_client)
                        if same:
                            same, note = logo_size_ok(reference_ratio, png_bytes, detect, *ball_range)
                        if not same:
                            logger.warning("article %s candidate #%d for %s still changed the logo (%s) -- left out",
                                           variant, i + 1, product["id"], note)
                            continue
                stored = store_article_image(s3_client, image_bucket, product["id"],
                                              f"{variant}_gemini_{i + 1}_{run_id}", png_bytes)
                results[variant].append({"key": stored["key"], "url": stored["url"],
                                          "model_id": gemini_model_id, "seed": None})
            except Exception:
                logger.exception("Failed to generate Gemini %s candidate #%d for product_id=%s",
                                  variant, i + 1, product["id"])

    for variant in variants:
        aspect_ratio = _VARIANT_ASPECT_RATIOS[variant]
        if cutout_png_bytes is not None:
            import random

            seed = random.randint(1, 2**31 - 1)
            try:
                background_png_bytes = call_bedrock_generate_background(
                    bedrock_image_client, image_model_id, background_prompts[variant], aspect_ratio, seed=seed,
                )
                composited_png_bytes = composite_ball_on_background(cutout_png_bytes, background_png_bytes)
                stored = store_article_image(s3_client, image_bucket, product["id"],
                                              f"{variant}_stability_{run_id}", composited_png_bytes)
                results[variant].append({"key": stored["key"], "url": stored["url"],
                                          "model_id": image_model_id, "seed": seed})
            except Exception:
                logger.exception("Failed to generate Stability %s candidate for product_id=%s",
                                  variant, product["id"])

    return results


def resolve_category_and_article_type(conn, product_type: str) -> tuple:
    """Migration 031: looks up (category_id, article_type_id) for a given
    products.product_type ('ball'/'bag'/'shoe', migration 019). Every
    article this module generates today is the sole seeded article_type
    row within its category (there's exactly one -- 'ball-review' under
    'bowling-balls') -- picked by display_order/id rather than a
    hardcoded slug so this function keeps working unchanged if/when a
    category ever grows a second article_type.

    Returns (None, None), never raises, when no category row is mapped
    to this product_type yet (e.g. 'bag'/'shoe' -- no Learn-site category
    exists for those today). category_id/article_type_id are nullable
    FKs on product_articles, same convention as core_id/coverstock_id on
    products, so an article for an not-yet-onboarded product_type still
    generates fine, just without a category/type label until a category
    row for it is added (migration 031's own header comment covers why
    this is deliberately its own taxonomy, not a reuse of product_type
    itself)."""
    with conn.cursor() as cur:
        cur.execute(
            """
            select c.id, at.id
            from categories c
            join article_types at on at.category_id = c.id
            where c.product_type = %s
            order by at.display_order, at.id
            limit 1
            """,
            (product_type,),
        )
        row = cur.fetchone()
        return (row[0], row[1]) if row else (None, None)


def store_article(conn, product_id: str, article: dict, source_video_ids: list,
                   sibling_product_ids: list, images: dict = None,
                   category_id: str = None, article_type_id: str = None) -> str:
    """Upsert -- a regenerate overwrites the existing row in place and
    resets status to 'pending' (see 022_product_articles.sql's own
    header comment for why: a previously-approved article going back
    through review on regenerate, rather than silently replacing live
    content, is deliberate).

    Persists visual_theme (migration 029) -- article.get("visual_theme")
    since it's an OPTIONAL field (_REQUIRED_ARTICLE_KEYS doesn't include
    it; an older/simpler model response may omit it entirely). This is
    always called with a FRESH article dict (a brand-new generation, or
    the combined regenerate_text+regenerate_images path -- see generate_
    article_for_product), so the theme being written here is always the
    model's own current-run derivation, never a stale reuse.

    category_id/article_type_id (migration 031) come from the caller's
    resolve_category_and_article_type(product["product_type"]) -- may be
    None for a not-yet-onboarded product_type, which is fine, they're
    nullable FKs."""
    images = images or {}
    has_images = bool(images)
    with conn.cursor() as cur:
        cur.execute(
            """
            insert into product_articles
                (product_id, status, title, hook, performance_summary, who_should_buy,
                 who_should_skip, pros, cons, buying_tips, verdict, faq, comparison_table,
                 sibling_product_ids, source_video_ids, generated_at, visual_theme,
                 action_shot_image_key, action_shot_image_url,
                 product_shot_image_key, product_shot_image_url, images_generated_at,
                 category_id, article_type_id)
            values (%s, 'pending', %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, now(), %s,
                    %s, %s, %s, %s, case when %s then now() else null end, %s, %s)
            on conflict (product_id) do update set
                status = 'pending',
                title = excluded.title,
                hook = excluded.hook,
                performance_summary = excluded.performance_summary,
                who_should_buy = excluded.who_should_buy,
                who_should_skip = excluded.who_should_skip,
                pros = excluded.pros,
                cons = excluded.cons,
                buying_tips = excluded.buying_tips,
                verdict = excluded.verdict,
                faq = excluded.faq,
                comparison_table = excluded.comparison_table,
                sibling_product_ids = excluded.sibling_product_ids,
                source_video_ids = excluded.source_video_ids,
                generated_at = excluded.generated_at,
                visual_theme = excluded.visual_theme,
                action_shot_image_key = excluded.action_shot_image_key,
                action_shot_image_url = excluded.action_shot_image_url,
                product_shot_image_key = excluded.product_shot_image_key,
                product_shot_image_url = excluded.product_shot_image_url,
                images_generated_at = excluded.images_generated_at,
                category_id = excluded.category_id,
                article_type_id = excluded.article_type_id,
                reviewed_at = null,
                resolved_by = null
            returning id
            """,
            (
                product_id, article["title"], article["hook"], article["performance_summary"],
                json.dumps(article["who_should_buy"]), json.dumps(article["who_should_skip"]),
                json.dumps(article["pros"]), json.dumps(article["cons"]), article["buying_tips"],
                article["verdict"], json.dumps(article["faq"]), json.dumps(article["comparison_table"]),
                json.dumps(sibling_product_ids), json.dumps(source_video_ids),
                article.get("visual_theme"),
                images.get("action_shot_image_key"), images.get("action_shot_image_url"),
                images.get("product_shot_image_key"), images.get("product_shot_image_url"),
                has_images,
                category_id, article_type_id,
            ),
        )
        article_id = cur.fetchone()[0]
    conn.commit()
    return article_id


def update_article_text_only(conn, product_id: str, article: dict, source_video_ids: list,
                              sibling_product_ids: list) -> str:
    """Text-half of a decoupled regenerate (generate_article_for_
    product's v7 docstring, added for Al's "decouple the article and
    image regenerate" ask). An UPDATE, not an upsert -- the row must
    already exist (raises ValueError otherwise; generate_article_for_
    product itself guards this earlier via fetch_existing_article, so
    hitting the raise here would mean that guard was skipped, i.e. a
    real bug upstream, not a normal path). Sets every text column store_
    article's own combined upsert sets, and resets status/reviewed_at/
    resolved_by the same way and for the same reason (022's own header
    comment: a regenerate should re-enter review rather than silently
    replace live content) -- but deliberately has NO action_shot_image_*/
    product_shot_image_*/images_generated_at columns in its SET clause
    at all, unlike store_article's upsert which always sets all of them
    together. That omission (not a null/False value -- the columns are
    simply absent from SET) is what lets a text-only regenerate run
    without ever touching an admin's already-selected images.

    DOES set visual_theme = %s (migration 029) -- a text regenerate runs
    a fresh Bedrock call, which re-derives its own fresh theme from the
    current article draft, so the persisted value should move forward
    with it, same as every other text field here."""
    with conn.cursor() as cur:
        cur.execute(
            """
            update product_articles set
                status = 'pending',
                title = %s,
                hook = %s,
                performance_summary = %s,
                who_should_buy = %s,
                who_should_skip = %s,
                pros = %s,
                cons = %s,
                buying_tips = %s,
                verdict = %s,
                faq = %s,
                comparison_table = %s,
                sibling_product_ids = %s,
                source_video_ids = %s,
                generated_at = now(),
                visual_theme = %s,
                reviewed_at = null,
                resolved_by = null
            where product_id = %s
            returning id
            """,
            (
                article["title"], article["hook"], article["performance_summary"],
                json.dumps(article["who_should_buy"]), json.dumps(article["who_should_skip"]),
                json.dumps(article["pros"]), json.dumps(article["cons"]), article["buying_tips"],
                article["verdict"], json.dumps(article["faq"]), json.dumps(article["comparison_table"]),
                json.dumps(sibling_product_ids), json.dumps(source_video_ids),
                article.get("visual_theme"),
                product_id,
            ),
        )
        row = cur.fetchone()
        if row is None:
            raise ValueError(f"No existing article for product_id={product_id} to text-regenerate")
        article_id = row[0]
    conn.commit()
    return article_id


def update_article_images_only(conn, product_id: str, images: dict) -> str:
    """Images-half of a decoupled regenerate (generate_article_for_
    product's v7 docstring). An UPDATE, not an upsert -- the row must
    already exist (raises ValueError otherwise, same posture as update_
    article_text_only). Sets ONLY the four image columns + images_
    generated_at; deliberately has no status/reviewed_at/resolved_by/text
    columns in its SET clause at all, per select_article_image_
    candidate's own established precedent (admin_api/service.py) that
    changing an article's images is "a lightweight admin action, not a
    review/approve workflow of its own" and shouldn't gate on or reset
    the separate text-review workflow. Also deliberately leaves visual_
    theme (migration 029) untouched -- an images-only regenerate has no
    fresh theme of its own to write (see generate_article_for_product's
    v7 docstring: it reuses the EXISTING row's persisted theme via
    fetch_existing_article, read but never rewritten here)."""
    with conn.cursor() as cur:
        cur.execute(
            """
            update product_articles set
                action_shot_image_key = %s,
                action_shot_image_url = %s,
                product_shot_image_key = %s,
                product_shot_image_url = %s,
                images_generated_at = now()
            where product_id = %s
            returning id
            """,
            (
                images.get("action_shot_image_key"), images.get("action_shot_image_url"),
                images.get("product_shot_image_key"), images.get("product_shot_image_url"),
                product_id,
            ),
        )
        row = cur.fetchone()
        if row is None:
            raise ValueError(f"No existing article for product_id={product_id} to images-regenerate")
        article_id = row[0]
    conn.commit()
    return article_id


def store_article_image_candidates(conn, article_id: str, candidates_by_variant: dict,
                                    locked_variants: set = None) -> None:
    """Persists EVERY candidate generate_article_image_candidates
    produced (not just the auto-selected one that landed in
    product_articles' own image columns via store_article) into
    026_product_article_image_candidates.sql's table, so an admin can
    later switch their pick via admin_api.select_article_image_candidate
    without re-running generation. candidates_by_variant being empty (no
    images generated this run, or the whole image step was skipped) is a
    normal no-op, not an error.

    locked_variants (default None/empty set) is the set of variants that
    ALREADY have a live candidate for this article -- computed by the
    caller (generate_article_for_product) by querying this same table
    for is_selected=true rows BEFORE this run's own new candidates are
    written, so it reflects an admin's pick (or a prior run's own
    auto-selection) from before this call, never this call's own output.
    For a variant in locked_variants: existing rows are left completely
    untouched (no delete) and every new candidate is inserted with
    is_selected=false -- appended as extra options for an admin to
    review, never replacing whichever one is currently live. For a
    variant NOT in locked_variants (this article has never had a
    selection for it -- a brand-new article, or the empty-candidates-
    list case below): behavior is unchanged from before this parameter
    existed -- existing rows are cleared and the new run's index-0
    candidate becomes is_selected=true, the same one generate_article_
    for_product mirrors onto product_articles' own flat image columns
    (both simply take candidates_by_variant[variant][0], never re-derive
    it independently).

    REAL INCIDENT #1 (2026-09-04): a regenerate of the same product
    (article row already existed, force=True path -- store_article's own
    upsert returns the SAME article_id it did the first time) crashed
    with a UniqueViolation on product_article_image_candidates_one_
    selected_idx. This function used to be insert-only, with no awareness
    that an article_id it's writing to might already have candidate rows
    from a PRIOR run -- the new run's own index-0-selected candidate for
    a variant collided with the old run's still-is_selected=true row for
    that same (article_id, variant) pair, the exact thing 026's own
    partial unique index exists to prevent. Fixed (at the time) by
    clearing a variant's existing candidate rows immediately before
    writing that variant's new ones -- but ONLY for variants this run
    actually produced new candidates for (an empty `candidates` list is
    skipped entirely, old rows and all), so a variant that totally failed
    THIS run doesn't lose whatever good candidates it already had from a
    previous run.

    REAL INCIDENT #2 (2026-09-06, Al): that unconditional-clear fix above
    was itself the bug Al then hit in practice -- "I am seeing article
    images get regenerated after I have already selected one that I
    like." Every regenerate (even a text-only one that also happens to
    touch images, or the daily batch re-running on an article that
    already has a picked image) was wiping out and re-rolling the dice on
    an admin's already-chosen image, because this function had no concept
    of "already selected" at all -- it always treated candidates_by_
    variant[variant][0] as the new live pick. Al's ask: "lock that down
    once we have selected one. Maybe bring in new images but never remove
    the existing ones." locked_variants is that lock -- see above."""
    if not candidates_by_variant:
        return
    locked_variants = locked_variants or set()
    with conn.cursor() as cur:
        for variant, candidates in candidates_by_variant.items():
            if not candidates:
                continue
            is_locked = variant in locked_variants
            if not is_locked:
                cur.execute(
                    "delete from product_article_image_candidates where article_id = %s and variant = %s",
                    (article_id, variant),
                )
            for i, candidate in enumerate(candidates):
                cur.execute(
                    """
                    insert into product_article_image_candidates
                        (article_id, variant, model_id, image_key, image_url, seed, is_selected)
                    values (%s, %s, %s, %s, %s, %s, %s)
                    """,
                    (
                        article_id, variant, candidate["model_id"], candidate["key"], candidate["url"],
                        candidate.get("seed"), (not is_locked) and i == 0,
                    ),
                )
    conn.commit()


def generate_article_for_product(conn, bedrock_client, model_id: str, product_id: str,
                                  s3_client=None, bedrock_image_client=None, bedrock_removebg_client=None,
                                  gemini_auth: dict = None, image_model_id: str = None,
                                  removebg_model_id: str = None, gemini_model_id: str = None,
                                  image_bucket: str = None, force: bool = False,
                                  regenerate_text: bool = True, regenerate_images: bool = True,
                                  image_variants: tuple = ("action_shot", "product_shot")) -> dict:
    """Orchestrates one product's full generation. force=True (the
    admin-triggered on-demand path -- see admin_api.queue_article_
    generation) skips the "already has an article" check the batch
    handler's own list_products_needing_article query applies; a human
    explicitly asking for a regenerate should always get one.

    s3_client/bedrock_image_client/bedrock_removebg_client/gemini_auth/
    image_model_id/removebg_model_id/gemini_model_id/image_bucket are all
    optional (default None) so existing/simpler callers -- and every
    test that only cares about the article TEXT -- don't need to thread
    image plumbing through just to call this. When ALL EIGHT are supplied
    AND regenerate_images is True (the real handler() always supplies
    the eight, per Al's "automatically with the article" answer), image
    generation runs as an extra best-effort step after the article text
    is available but before it's stored: generate_article_image_
    candidates produces up to 3 candidates per shot (see that function's
    own docstring), index 0 of each variant's list becomes the auto-
    selected default, and every candidate -- not just the auto-selected
    one -- is then persisted via store_article_image_candidates so an
    admin can pick a different one later without regenerating. bedrock_
    image_client/bedrock_removebg_client are separate clients from
    bedrock_client (not reused) -- each scoped to its own Region (see
    DEFAULT_BEDROCK_IMAGE_REGION/DEFAULT_BEDROCK_REMOVE_BG_REGION/this
    module's docstring). gemini_auth is not a Bedrock client at all --
    it's the {"access_token", "project_id", "region"} bundle handler()
    builds from a minted service-account Bearer token (see mint_gemini_
    access_token and call_gemini_for_image's own docstrings for why
    Gemini/Vertex AI is called directly instead, as of v5).

    v7 (2026-09-05): regenerate_text/regenerate_images (both default
    True, so every existing caller -- the daily batch and the original
    combined admin "Generate/Regenerate" trigger -- behaves exactly as
    before this change, one store_article upsert, text+images together,
    status always reset) let Al's "decouple the article and image
    regenerate" request run either half independently:
      - regenerate_text=True, regenerate_images=False ("Regenerate
        text"): re-runs the Bedrock article-text call as always, but
        writes via update_article_text_only instead of store_article --
        same status/reviewed_at/resolved_by reset, but the four image
        columns and images_generated_at are never touched, so an admin's
        already-picked images survive untouched.
      - regenerate_text=False, regenerate_images=True ("Regenerate
        images"): skips the Bedrock article-text call entirely and
        reuses the EXISTING row's own performance_summary/hook/visual_
        theme (via fetch_existing_article) as the `article` dict passed
        into generate_article_image_candidates. visual_theme (migration
        029, added 2026-09-06 for Al's "images drifted away from
        matching the ball's name" report) is now PERSISTED, so this
        reuses the actual name-derived scene concept a prior text
        generation produced, not a degraded fallback -- before 029, this
        path had no visual_theme to reuse at all (it was a transient
        Bedrock-response field), so build_gemini_scene_prompt/build_
        background_prompts' fallback to performance_summary/hook fired
        on EVERY images-only regenerate, quietly downgrading the scene
        prompt's specificity each time (see 029's own header comment for
        the incident). That fallback chain (_resolve_visual_context)
        still exists and still applies here for the genuinely theme-less
        case -- an article generated before 029, or a response that
        omitted the optional field -- just no longer as the routine path.
        Writes go through update_article_images_only, which -- per
        select_article_image_candidate's own established precedent that
        changing an article's images is "a lightweight admin action, not
        a review/approve workflow of its own" -- does NOT reset status/
        reviewed_at/resolved_by, and deliberately leaves visual_theme
        untouched too (nothing fresh to write on this path). Requires an
        existing article row (there's no text to draw image-prompt
        context from otherwise); the reason "no_existing_article_to_
        regenerate" covers this.
      - regenerate_text=False, regenerate_images=False is a no-op caller
        error, not a real use case; guarded defensively rather than
        silently doing nothing expensive.

    v8 (2026-09-07): image_variants (default both, unchanged behavior)
    narrows a regenerate_images=True run to just ("action_shot",) or
    ("product_shot",) -- Al: "missing some product shots still. can we
    add the ability to just generate a new product or action shot
    individually", so a still-good action_shot doesn't get regenerated
    (burning an API call, and risking dislodging a good image) just to
    fill in a missing product_shot, or vice versa. Passed straight
    through to generate_article_image_candidates's own `variants` param;
    the `images` dict-building loop below already only writes an entry
    for a variant that's actually in candidates_by_variant or has an
    existing value, so a variant excluded from image_variants simply
    never has a fresh key computed here and falls through to the
    existing-value branch -- no other change needed for the excluded
    variant to be left completely alone."""
    if not regenerate_text and not regenerate_images:
        return {"product_id": product_id, "generated": False, "reason": "nothing_to_regenerate"}

    product = fetch_product_content(conn, product_id)
    if product is None:
        return {"product_id": product_id, "generated": False, "reason": "product_not_found"}

    if not product["videos"]:
        return {"product_id": product_id, "generated": False, "reason": "no_qualifying_videos"}

    siblings = infer_sibling_products(conn, product)

    # Fetched unconditionally, not just for the decoupled branches, as of
    # Al's "lock down an already-selected image" fix (2026-09-06): the
    # combined regenerate_text+regenerate_images path also needs to know
    # which variants (if any) already have a live pick, so it can leave
    # that pick alone. None for a genuinely new product/article.
    existing = fetch_existing_article(conn, product_id)
    if existing is None and (not regenerate_text or not regenerate_images):
        return {"product_id": product_id, "generated": False, "reason": "no_existing_article_to_regenerate"}

    if regenerate_text:
        prompt = build_article_prompt(product, siblings)
        raw = call_bedrock_for_article(bedrock_client, model_id, prompt)
        article = parse_article_json(raw)
    else:
        article = existing

    candidates_by_variant = {}
    if (regenerate_images and s3_client is not None and bedrock_image_client is not None
            and bedrock_removebg_client is not None and gemini_auth and image_model_id
            and removebg_model_id and gemini_model_id and image_bucket):
        candidates_by_variant = generate_article_image_candidates(
            conn, bedrock_image_client, bedrock_removebg_client, gemini_auth, s3_client,
            image_model_id, removebg_model_id, gemini_model_id, image_bucket, product, article,
            variants=image_variants, logo_check_client=bedrock_client,
        )

    # Which variants already have a live pick -- an admin's explicit
    # select_article_image_candidate call, or just a prior run's own
    # auto-selection, either way. Queried BEFORE this run's own new
    # candidates get stored below, so it reflects the OLD state, never
    # this run's output. Gated on regenerate_images (not just
    # candidates_by_variant): a text-only regenerate must leave `images`
    # completely empty either way (update_article_text_only doesn't take
    # images at all, and the returned images_generated flag below should
    # stay accurate to "did an image step actually run"), so there's no
    # reason to even ask the question there.
    locked_variants = set()
    if existing is not None and regenerate_images:
        with conn.cursor() as cur:
            cur.execute(
                "select variant from product_article_image_candidates where article_id = %s and is_selected",
                (existing["id"],),
            )
            locked_variants = {row[0] for row in cur.fetchall()}

    images = {}
    if regenerate_images:
        for variant in ("action_shot", "product_shot"):
            variant_candidates = candidates_by_variant.get(variant) or []
            existing_key = existing.get(f"{variant}_image_key") if existing else None
            if variant_candidates and variant not in locked_variants:
                # A fresh pick from this run's own new candidates -- the
                # normal case for a never-yet-selected variant.
                images[f"{variant}_image_key"] = variant_candidates[0]["key"]
                images[f"{variant}_image_url"] = variant_candidates[0]["url"]
            elif existing_key:
                # Either (a) this variant is locked -- already has a live
                # pick that a regenerate must never dislodge (Al's ask,
                # 2026-09-06: "lock that down once we have selected one
                # ... bring in new images but never remove the existing
                # ones") -- or (b) it simply produced NO new candidates
                # this run (every Gemini/Stability call failed) and there
                # IS an existing image to fall back to, the same "don't
                # destroy existing good state on a partial failure"
                # posture this module already applies to the candidates
                # table itself. Either way, write back the SAME value
                # rather than omitting it: store_article's upsert and
                # update_article_images_only's UPDATE both SET all four
                # image columns unconditionally whenever they run at all
                # (unlike update_article_text_only, which structurally
                # omits them), so leaving a variant out of `images` here
                # would NULL it out instead of leaving it alone. New
                # candidates (if any) for a locked variant still get
                # appended to the candidates table below for an admin to
                # review -- they just don't become the live image
                # automatically.
                images[f"{variant}_image_key"] = existing_key
                images[f"{variant}_image_url"] = existing[f"{variant}_image_url"]
            # else: no new candidates AND no existing image for this
            # variant -- genuinely nothing to write, same original no-op.

    source_video_ids = [v["id"] for v in product["videos"]]
    sibling_product_ids = [s["id"] for s in siblings]

    if regenerate_text and regenerate_images:
        category_id, article_type_id = resolve_category_and_article_type(conn, product.get("product_type"))
        article_id = store_article(conn, product_id, article, source_video_ids, sibling_product_ids, images=images,
                                    category_id=category_id, article_type_id=article_type_id)
    elif regenerate_text:
        article_id = update_article_text_only(conn, product_id, article, source_video_ids, sibling_product_ids)
    else:
        article_id = existing["id"]
        if images:
            update_article_images_only(conn, product_id, images)

    store_article_image_candidates(conn, article_id, candidates_by_variant, locked_variants)

    return {
        "product_id": product_id, "generated": True, "article_id": article_id,
        "video_count": len(source_video_ids), "sibling_count": len(sibling_product_ids),
        "images_generated": bool(images),
    }


# ---------------------------------------------------------------------
# VIDEO ARTICLES (migration 040) -- phase 3 of Bowling Tips. An article
# written from one learn_videos transcript (an admin-picked YouTube tips
# video) instead of about a ball. Al: "using a similar workflow that we
# have for balls it will generate an article with that video inline" --
# triggered by the Learn Videos page's Generate Article button (handler's
# {"learn_video_id": ...} shape), AI images through the same Gemini path
# as ball articles (text-to-image, no reference photo), and an intro /
# sections / key takeaways / FAQ / bottom-line shape. Stored in
# product_articles with learn_video_id set instead of product_id, so it
# goes through the same review queue, slugging, and image-candidate
# tooling as a ball article.
# ---------------------------------------------------------------------

# Haiku 4.5 has plenty of context for a whole tips-video transcript (a
# 20-minute video is ~20K chars); the cap only guards a multi-hour
# livestream from blowing the request up.
DEFAULT_VIDEO_TRANSCRIPT_MAX_CHARS = 60_000
# A video article's sections run longer than a ball article's fields.
DEFAULT_VIDEO_ARTICLE_MAX_TOKENS = 4500

_REQUIRED_VIDEO_ARTICLE_KEYS = ("title", "hook", "sections", "key_takeaways", "faq", "verdict")


def fetch_learn_video_content(conn, learn_video_id: str):
    """The video row plus its category path ("Bowling Tips > Spare
    Shooting"), or None if there's no such video."""
    with conn.cursor() as cur:
        cur.execute(
            """
            select lv.id, lv.youtube_video_id, lv.title, lv.channel_title, lv.description,
                   lv.duration_seconds, lv.transcript, lv.category_id,
                   cp.author_name as partner_author_name
            from learn_videos lv
            -- Migration 041: a partner channel's videos are written in the
            -- creators' own voice, under their byline.
            left join creator_partners cp on lower(cp.channel_title) = lower(lv.channel_title)
            where lv.id = %s
            """,
            (learn_video_id,),
        )
        row = cur.fetchone()
        if row is None:
            return None
        columns = [d[0] for d in cur.description]
        video = dict(zip(columns, row))
        cur.execute(
            """
            with recursive path as (
                select id, name, parent_id, 0 as depth from categories where id = %s
                union all
                select c.id, c.name, c.parent_id, path.depth + 1 from categories c join path on c.id = path.parent_id
            )
            select name from path order by depth desc
            """,
            (video["category_id"],),
        )
        video["category_path"] = [r[0] for r in cur.fetchall()]
    return video


def fetch_existing_video_article(conn, learn_video_id: str):
    with conn.cursor() as cur:
        cur.execute(
            """
            select id, title, hook, verdict, visual_theme, sections, key_takeaways,
                   action_shot_image_key, action_shot_image_url,
                   product_shot_image_key, product_shot_image_url
            from product_articles where learn_video_id = %s
            """,
            (learn_video_id,),
        )
        row = cur.fetchone()
        if row is None:
            return None
        return dict(zip([d[0] for d in cur.description], row))


def build_video_article_prompt(video: dict) -> str:
    """One Bedrock call returning the whole video article as JSON. Same
    "only what the source supports" posture as build_article_prompt, with
    the transcript as the single source. Auto-captions mishear bowling
    terms, so the model is told to correct obvious ones rather than
    repeat them.

    Voice (migration 041): a partner channel's video (partner_author_name
    set) is written in the creators' own first-person voice, as their
    article adapted from their video -- Al: "it should be written by brad
    and kyle as the authors and not as a third person reviewing the
    video". Everything else stays a third-person BowlerDepot article
    that credits the creator."""
    transcript = (video.get("transcript") or "")[:DEFAULT_VIDEO_TRANSCRIPT_MAX_CHARS]
    creator = video.get("channel_title") or "the video's creator"
    author = video.get("partner_author_name")
    category = " > ".join(video.get("category_path") or []) or "Bowling Tips"
    description = (video.get("description") or "").strip()[:1500]
    if author:
        voice = (
            f"You are writing an instructional article for The Bowler Depot's Learn site AS {author}, the "
            f"creators of the video below, in your own first-person voice (\"we\", \"our\", \"us\"). It "
            "is your article, adapted from your video, which will be embedded in it -- clear, practical, "
            "encouraging, and specific, the way you'd coach a bowler in person. Every tip, drill, and claim "
            "must come from the video transcript below: do not add advice, statistics, or techniques the "
            "video doesn't contain, and do not invent personal stories, experiences, or quotes that aren't "
            "in it. Where the transcript makes clear one of you made a point, you may name who (e.g. "
            "\"as Kyle likes to put it\"); otherwise speak as \"we\". Never describe yourselves in the "
            "third person or as people featured in a video (\"In the video, they explain...\").\n\n"
            "Write the article as a standalone read, not a transcript summary: organize the advice into a "
            "logical flow a reader can follow without watching, and refer to the video only as \"our "
            "video\" when pointing readers to it. Leave out channel "
        )
    else:
        voice = (
            "You are writing an instructional article for The Bowler Depot's Learn site, in the voice of an "
            "experienced bowling coach writing for the site's own readers -- clear, practical, encouraging, and "
            "specific. The article is based entirely on ONE YouTube video, which will be embedded in the "
            "article. Every tip, drill, and claim must come from the video transcript below -- do not add "
            "advice, statistics, or techniques the video doesn't contain, and do not invent quotes.\n\n"
            f"The video is by {creator}. Credit them naturally where it helps the reader (\"In the video, "
            f"{creator} explain...\"), but write the article as a standalone read, not a transcript summary: "
            "organize the advice into a logical flow a reader can follow without watching. Leave out channel "
        )
    return (
        voice +
        "housekeeping -- intros, subscribe/like requests, giveaways or free-gift offers, sponsor reads, "
        "and sign-offs. The transcript may be auto-generated captions with no punctuation and occasional "
        "misheard words; silently correct obvious mishearings of bowling terms (e.g. \"hook\", \"pocket\", "
        "\"axis rotation\", \"PAP\") and never mention the transcript itself.\n\n"
        f"Learn site category: {category}\n"
        f"Video title: {video.get('title') or 'untitled'}\n"
        + (f"Video description: {description}\n" if description else "")
        + f"\nTranscript:\n{transcript}\n\n"
        "Return ONLY a single JSON object (no markdown fence, no commentary before or after) with exactly "
        "these keys:\n"
        "  title: a specific, benefit-driven headline for the article (not just the video's title)\n"
        "  hook: a 2-4 sentence opening that sets up the problem this advice solves for the reader\n"
        "  sections: array of 3-7 {\"heading\": ..., \"body\": ...} objects -- the article body, in the "
        "order a reader should learn it. Each heading is short and specific (e.g. \"Pick a Spot, Not the "
        "Pins\"); each body is 1-3 paragraphs of plain text, paragraphs separated by a blank line (\\n\\n). "
        "If the video presents numbered tips, give each its own section.\n"
        "  key_takeaways: array of 3-6 short, actionable bullet strings a reader could remember on the lanes\n"
        "  faq: array of 3-5 {\"question\": ..., \"answer\": ...} objects, each grounded in something the "
        "video actually covers -- a question a bowler would really ask about this advice, not a generic one\n"
        "  verdict: a 2-3 sentence bottom line -- what to practice first and why\n"
        "  visual_theme: OPTIONAL. 1-2 sentences describing a scene that expresses this article's central "
        "tip through objects and setting only -- no people, hands, or body parts (e.g. a ball resting on the "
        "approach dots at the second step for a timing article; a single pin standing under a spotlight for "
        "spare shooting; a quiet lane at dawn with the arrows glowing for a mental-game article). No text. "
        "Never shown to readers.\n"
    )


def parse_video_article_json(raw_text: str) -> dict:
    """Same fence-stripping/required-key posture as parse_article_json,
    plus shape checks on sections (a malformed section array would render
    as a broken article, and there's no partial-field review UI)."""
    text = raw_text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Bedrock response was not valid JSON: {exc}") from exc
    missing = [k for k in _REQUIRED_VIDEO_ARTICLE_KEYS if k not in data]
    if missing:
        raise ValueError(f"Bedrock response JSON missing required keys: {missing}")
    sections = data["sections"]
    if not isinstance(sections, list) or not sections or not all(
        isinstance(sec, dict) and sec.get("heading") and sec.get("body") for sec in sections
    ):
        raise ValueError("Bedrock response 'sections' must be a non-empty list of {heading, body} objects")
    if not isinstance(data["key_takeaways"], list) or not isinstance(data["faq"], list):
        raise ValueError("Bedrock response 'key_takeaways' and 'faq' must be lists")
    return data


# Bowling Tips house art style (2026-09-30) -- Al: "can we use some more
# context to generate better images, could we have a general theme like a
# comic book like look". Video articles only: ball reviews stay
# photorealistic, built from the real ball photo, since a comic rendering
# would redraw the ball's actual cover and logo.
VIDEO_ARTICLE_ART_STYLES = {
    # Al chose no people after every human-figure round got bowling form
    # wrong (grip, timing, anatomy) across five styles; the first
    # published article's photoreal, people-free lane is the baseline.
    "photoreal": (
        "Photorealistic, premium editorial photography: rich but natural color, cinematic lighting, shallow "
        "depth of field, crisp detail on the lane surface and pins."
    ),
    "comic": (
        "Classic comic book art: bold black ink outlines, flat saturated colors, halftone dot shading, "
        "dramatic angles, speed lines and motion streaks -- like a single panel from a sports comic."
    ),
}
VIDEO_ARTICLE_ART_STYLE_KEY = "photoreal"
VIDEO_ARTICLE_ART_STYLE = VIDEO_ARTICLE_ART_STYLES[VIDEO_ARTICLE_ART_STYLE_KEY]

# One consistent series look for every Bowling Tips image -- Al: "make sure
# we keep them having a solid theme so there is continuity between
# articles". Palette is the Learn site's own (tailwind.config.js: ink
# #0f0f2d, accent #1f439e, alert #d14343, paper #faf8f4).
VIDEO_ARTICLE_SERIES_LOOK = (
    "Series look -- every image in this series must match it: the color story is the site's palette of deep "
    "navy (#0f0f2d), royal blue (#1f439e), signal red (#d14343), and warm cream (#faf8f4), carried by the "
    "lighting and accents (navy shadows, blue and red accent lights, warm cream highlights) with natural "
    "wood tones on the lanes; the same classic bowling alley every time (warm wood lanes, polished approach, "
    "mid-century details, soft overhead lights); a thin black border around the whole image."
)

def build_video_scene_prompt(video: dict, article: dict, variant: str) -> str:
    """Text-to-image prompt for a video article's artwork: a people-free
    scene (Al, after every human-figure attempt got bowling form wrong:
    "No people, styled scenes"), grounded in the article itself -- title,
    category, section headings, key takeaways, and the model's own
    visual_theme -- in the series look (VIDEO_ARTICLE_ART_STYLE +
    VIDEO_ARTICLE_SERIES_LOOK), so the tip is expressed through the lane,
    the ball, the pins, the arrows and dots. Creator names are stripped
    from everything handed to the image model."""
    channel = (video.get("channel_title") or "").strip()

    def _no_names(text: str) -> str:
        # A titled "...with Brad and Kyle" prompt invites a likeness.
        if channel:
            text = re.sub(r"\s*(with|by|from)?\s*" + re.escape(channel), "", text, flags=re.IGNORECASE)
        return text.strip(" |-:")

    title = _no_names(article.get("title") or video.get("title") or "") or "bowling tips"
    headings = [_no_names(s.get("heading")) for s in (article.get("sections") or [])
                if isinstance(s, dict) and s.get("heading")]
    takeaways = [_no_names(t) for t in (article.get("key_takeaways") or []) if isinstance(t, str)]
    category = " > ".join(video.get("category_path") or [])
    concept = _no_names((article.get("visual_theme") or "").strip()) or (
        f"an evocative bowling-alley scene that captures the idea of: {title}"
    )
    context_lines = [f"Article: \"{title}\""]
    if category:
        context_lines.append(f"Topic: {category}")
    if headings:
        context_lines.append("What the article covers: " + "; ".join(headings[:7]))
    if takeaways:
        context_lines.append("Key takeaways: " + "; ".join(takeaways[:6]))
    if variant == "action_shot":
        framing = "a wide 16:9 hero image -- a cinematic composition with depth and atmosphere"
    else:
        framing = (
            "a square image with one clear focal subject near the center and a simple background, so it "
            "still reads at thumbnail size"
        )
    return (
        f"Create {framing} for a bowling instruction article.\n"
        + "\n".join(context_lines)
        + f"\nScene: {concept}\n"
        f"Style: {VIDEO_ARTICLE_ART_STYLE}\n"
        f"{VIDEO_ARTICLE_SERIES_LOOK}\n"
        "Express the article's idea through the environment and objects only: the lane, the approach dots "
        "and the arrows, the gutters, the pins, a single bowling ball. Do not include any person: no "
        "people, faces, hands, arms, legs, feet, shoes, gloves, silhouettes, shadows of people, or figures "
        "of any kind, even blurred or in the background. Objects are physically accurate: a regulation "
        "wooden lane with gutters, seven arrows and the dots on the approach, ten white pins with red neck "
        "stripes standing in the standard triangle with the head pin in front, a "
        "plain generic bowling ball with no logo or printing, resting or rolling on the lane (never "
        "floating). Absolutely no text of any kind: no lettering, captions, numbers, signs, logos, brand "
        "names, scoreboards with writing, or watermarks -- including on equipment."
    )


def generate_video_article_image_candidates(gemini_auth: dict, s3_client, gemini_model_id: str, image_bucket: str,
                                            video: dict, article: dict,
                                            variants: tuple = ("action_shot", "product_shot")) -> dict:
    """Same candidate shape and interleaved retry-session loop as
    generate_article_image_candidates' Gemini half (see its v6 incident
    note on why variants interleave), minus the reference photo. Stored
    under article-images/learn-videos/{id}/ -- still inside the
    image_resizer's article-images/ allowed prefix."""
    gemini_session = get_gemini_requests_session()
    run_id = _new_image_generation_run_id()
    storage_id = f"learn-videos/{video['id']}"
    results = {variant: [] for variant in variants}
    for i in range(NUM_GEMINI_CANDIDATES_PER_VARIANT):
        for variant in variants:
            try:
                prompt = build_video_scene_prompt(video, article, variant)
                if i == 1:
                    prompt += " (Generate a distinct alternate composition/angle from the previous attempt.)"
                elif i > 1:
                    prompt += f" (Generate composition/angle #{i + 1}, distinctly different from all previous attempts.)"
                png_bytes = call_gemini_for_image(gemini_auth, gemini_model_id, prompt, None,
                                                   _VARIANT_ASPECT_RATIOS[variant], session=gemini_session)
                stored = store_article_image(s3_client, image_bucket, storage_id,
                                             f"{variant}_gemini_{i + 1}_{run_id}", png_bytes)
                results[variant].append({"key": stored["key"], "url": stored["url"],
                                         "model_id": gemini_model_id, "seed": None})
            except Exception:
                logger.exception("Failed to generate Gemini %s candidate #%d for learn_video_id=%s",
                                 variant, i + 1, video["id"])
    return results


def store_video_article(conn, learn_video_id: str, article: dict, images: dict = None,
                        category_id: str = None, author_name: str = None) -> str:
    """Upsert on learn_video_id -- store_article's video twin. Same reset
    to 'pending' with reviewed_at/resolved_by cleared on a regenerate
    (022's "a regenerate re-enters review" rule). Ball-only columns get
    their empty defaults; article_type_id stays null (article_types are
    per-category labels -- the Learn eyebrow shows the category path for
    video articles instead)."""
    images = images or {}
    with conn.cursor() as cur:
        cur.execute(
            """
            insert into product_articles
                (learn_video_id, status, title, hook, verdict, sections, key_takeaways, faq,
                 who_should_buy, who_should_skip, pros, cons, comparison_table, sibling_product_ids,
                 source_video_ids, generated_at, visual_theme,
                 action_shot_image_key, action_shot_image_url, product_shot_image_key, product_shot_image_url,
                 images_generated_at, category_id, sync_to_bigcommerce, author_name)
            values (%s, 'pending', %s, %s, %s, %s, %s, %s,
                    '[]', '[]', '[]', '[]', '[]', '[]', '[]', now(), %s,
                    %s, %s, %s, %s, case when %s then now() else null end, %s, false, %s)
            on conflict (learn_video_id) do update set
                status = 'pending',
                title = excluded.title,
                hook = excluded.hook,
                verdict = excluded.verdict,
                sections = excluded.sections,
                key_takeaways = excluded.key_takeaways,
                faq = excluded.faq,
                generated_at = excluded.generated_at,
                visual_theme = excluded.visual_theme,
                action_shot_image_key = excluded.action_shot_image_key,
                action_shot_image_url = excluded.action_shot_image_url,
                product_shot_image_key = excluded.product_shot_image_key,
                product_shot_image_url = excluded.product_shot_image_url,
                images_generated_at = excluded.images_generated_at,
                category_id = excluded.category_id,
                author_name = excluded.author_name,
                reviewed_at = null,
                resolved_by = null
            returning id
            """,
            (
                learn_video_id, article["title"], article["hook"], article["verdict"],
                json.dumps(article["sections"]), json.dumps(article["key_takeaways"]), json.dumps(article["faq"]),
                article.get("visual_theme"),
                images.get("action_shot_image_key"), images.get("action_shot_image_url"),
                images.get("product_shot_image_key"), images.get("product_shot_image_url"),
                bool(images), category_id, author_name,
            ),
        )
        article_id = cur.fetchone()[0]
    conn.commit()
    return article_id


def update_video_article_text_only(conn, learn_video_id: str, article: dict, author_name: str = None) -> str:
    """Text half of a decoupled regenerate -- update_article_text_only's
    video twin: resets review, never touches the image columns."""
    with conn.cursor() as cur:
        cur.execute(
            """
            update product_articles set
                status = 'pending', title = %s, hook = %s, verdict = %s, sections = %s,
                key_takeaways = %s, faq = %s, generated_at = now(), visual_theme = %s,
                author_name = %s, reviewed_at = null, resolved_by = null
            where learn_video_id = %s
            returning id
            """,
            (article["title"], article["hook"], article["verdict"], json.dumps(article["sections"]),
             json.dumps(article["key_takeaways"]), json.dumps(article["faq"]), article.get("visual_theme"),
             author_name, learn_video_id),
        )
        row = cur.fetchone()
        if row is None:
            raise ValueError(f"No existing article for learn_video_id={learn_video_id} to text-regenerate")
    conn.commit()
    return row[0]


def update_video_article_images_only(conn, learn_video_id: str, images: dict) -> str:
    """Image half -- like update_article_images_only, doesn't reset review."""
    with conn.cursor() as cur:
        cur.execute(
            """
            update product_articles set
                action_shot_image_key = %s, action_shot_image_url = %s,
                product_shot_image_key = %s, product_shot_image_url = %s,
                images_generated_at = now()
            where learn_video_id = %s
            returning id
            """,
            (images.get("action_shot_image_key"), images.get("action_shot_image_url"),
             images.get("product_shot_image_key"), images.get("product_shot_image_url"), learn_video_id),
        )
        row = cur.fetchone()
        if row is None:
            raise ValueError(f"No existing article for learn_video_id={learn_video_id} to images-regenerate")
    conn.commit()
    return row[0]


def clear_learn_video_generation_status(conn, learn_video_id: str) -> None:
    # Migration 040's live marker -- see clear_article_generation_status.
    try:
        conn.rollback()
        with conn.cursor() as cur:
            cur.execute(
                "update learn_videos set article_generation_started_at = null, article_generation_mode = null "
                "where id = %s",
                (learn_video_id,),
            )
        conn.commit()
    except Exception:
        logger.exception("Failed to clear article generation status for learn_video_id=%s", learn_video_id)


def generate_article_for_learn_video(conn, bedrock_client, model_id: str, learn_video_id: str,
                                     s3_client=None, gemini_auth: dict = None, gemini_model_id: str = None,
                                     image_bucket: str = None, regenerate_text: bool = True,
                                     regenerate_images: bool = True,
                                     image_variants: tuple = ("action_shot", "product_shot")) -> dict:
    """generate_article_for_product's video twin, same regenerate_text /
    regenerate_images / image_variants semantics (see its v7/v8 notes)
    and the same "an admin-selected image candidate is locked" rule."""
    if not regenerate_text and not regenerate_images:
        return {"learn_video_id": learn_video_id, "generated": False, "reason": "nothing_to_regenerate"}
    video = fetch_learn_video_content(conn, learn_video_id)
    if video is None:
        return {"learn_video_id": learn_video_id, "generated": False, "reason": "learn_video_not_found"}
    if not (video.get("transcript") or "").strip():
        return {"learn_video_id": learn_video_id, "generated": False, "reason": "no_transcript"}
    existing = fetch_existing_video_article(conn, learn_video_id)
    if existing is None and (not regenerate_text or not regenerate_images):
        return {"learn_video_id": learn_video_id, "generated": False, "reason": "no_existing_article_to_regenerate"}

    if regenerate_text:
        raw = call_bedrock_for_article(bedrock_client, model_id, build_video_article_prompt(video),
                                       max_tokens=DEFAULT_VIDEO_ARTICLE_MAX_TOKENS)
        article = parse_video_article_json(raw)
    else:
        article = existing

    candidates_by_variant = {}
    if regenerate_images and s3_client is not None and gemini_auth and gemini_model_id and image_bucket:
        candidates_by_variant = generate_video_article_image_candidates(
            gemini_auth, s3_client, gemini_model_id, image_bucket, video, article, variants=image_variants,
        )

    locked_variants = set()
    if existing is not None and regenerate_images:
        with conn.cursor() as cur:
            cur.execute(
                "select variant from product_article_image_candidates where article_id = %s and is_selected",
                (existing["id"],),
            )
            locked_variants = {row[0] for row in cur.fetchall()}

    images = {}
    if regenerate_images:
        for variant in ("action_shot", "product_shot"):
            variant_candidates = candidates_by_variant.get(variant) or []
            existing_key = existing.get(f"{variant}_image_key") if existing else None
            if variant_candidates and variant not in locked_variants:
                images[f"{variant}_image_key"] = variant_candidates[0]["key"]
                images[f"{variant}_image_url"] = variant_candidates[0]["url"]
            elif existing_key:
                images[f"{variant}_image_key"] = existing_key
                images[f"{variant}_image_url"] = existing[f"{variant}_image_url"]

    if regenerate_text and regenerate_images:
        article_id = store_video_article(conn, learn_video_id, article, images=images,
                                         category_id=video["category_id"],
                                         author_name=video.get("partner_author_name"))
    elif regenerate_text:
        article_id = update_video_article_text_only(conn, learn_video_id, article,
                                                    author_name=video.get("partner_author_name"))
    else:
        article_id = existing["id"]
        if images:
            update_video_article_images_only(conn, learn_video_id, images)
    store_article_image_candidates(conn, article_id, candidates_by_variant, locked_variants)
    return {"learn_video_id": learn_video_id, "generated": True, "article_id": article_id,
            "images_generated": bool(images)}


def run_signage_job(conn, event, *, s3_client, bedrock_client, model_id, gemini_auth, gemini_model_id, image_bucket):
    """{"signage": "stills" | "animate" | "locate", "article_id": ..., "source": ...} from admin_api
    (runbook 6cn). Any failure marks the row 'failed' with the error, so the
    admin section shows it instead of spinning forever."""
    import signage

    article_id = event["article_id"]
    try:
        ctx = signage.load_signage_context(conn, article_id)
        if not gemini_auth:
            raise RuntimeError("Google (Vertex AI) credentials aren't configured on this deployment")
        if event["signage"] == "stills":
            # Every still is outpainted from a source image (runbook 6co --
            # straight 9:16 from the square product photo came back
            # letterboxed). Al picks the source in admin.
            import requests

            source = event.get("source") or ("action_shot" if ctx["action_shot_url"] else "new")
            if source not in signage.STILL_SOURCES:
                raise ValueError(f"Unknown signage source {source!r}")
            session = get_gemini_requests_session()
            gemini_call = lambda prompt, ref, ratio: call_gemini_for_image(  # noqa: E731
                gemini_auth, gemini_model_id, prompt, ref, ratio, session=session)
            if source == "new":
                # A fresh themed scene, made exactly like the article's own
                # action shot (16:9, same prompt and product reference),
                # then outpainted like any other source.
                product = fetch_product_content(conn, ctx["product_id"])
                article = fetch_existing_article(conn, ctx["product_id"])
                raw = fetch_reference_image_bytes(fetch_reference_image_url(conn, ctx["product_id"]))
                scene_prompt = build_gemini_scene_prompt(product, article, "action_shot",
                                                         estimate_ball_frame_fill_ratio(raw))
                source_png = gemini_call(scene_prompt, _reference_image_to_base64_png(raw), _ACTION_SHOT_ASPECT_RATIO)
            else:
                url = ctx[f"{source}_url"]
                if not url:
                    raise RuntimeError(f"This article has no {source.replace('_', ' ')} to start from")
                r = requests.get(url, timeout=30)
                r.raise_for_status()
                source_png = r.content
            return signage.generate_stills(
                conn, ctx, source_png=source_png, gemini_call=gemini_call,
                s3_client=s3_client, image_bucket=image_bucket, bedrock_client=bedrock_client, model_id=model_id,
            )
        if event["signage"] == "animate":
            if not ctx["selected_still_url"]:
                raise RuntimeError("Pick a still before animating")
            import boto3
            import requests

            still = requests.get(ctx["selected_still_url"], timeout=30)
            still.raise_for_status()
            session = get_gemini_requests_session()
            renderer = os.environ.get("SIGNAGE_RENDERER_FUNCTION_NAME")
            if not renderer:
                raise RuntimeError("SIGNAGE_RENDERER_FUNCTION_NAME isn't configured on this deployment")
            lambda_client = boto3.client("lambda")
            return signage.animate(
                conn, ctx, still_png=still.content,
                veo_call=lambda png, prompt: signage.call_veo(
                    session, gemini_auth["access_token"], gemini_auth["project_id"], png, prompt),
                veo_extend_call=lambda mp4, prompt: signage.call_veo(
                    session, gemini_auth["access_token"], gemini_auth["project_id"], None, prompt, extend_mp4=mp4),
                s3_client=s3_client, image_bucket=image_bucket,
                detect_call=lambda png, prompt: signage.call_gemini_detect(
                    session, gemini_auth["access_token"], gemini_auth["project_id"], png, prompt),
                hole_check=lambda mp4, pos: signage.check_holes(mp4, pos, bedrock_client),
                invoke_renderer=lambda payload: lambda_client.invoke(
                    FunctionName=renderer, InvocationType="Event", Payload=json.dumps(payload)),
            )
        if event["signage"] == "locate":
            # Re-detect the ball for the callout dots (runbook 6ct). Never
            # marks the row failed -- a ready, approved signage stays as is.
            import requests

            if not ctx["selected_still_url"]:
                return {"article_id": article_id, "skipped": "no selected still"}
            still = requests.get(ctx["selected_still_url"], timeout=30)
            still.raise_for_status()
            session = get_gemini_requests_session()
            return signage.relocate(
                conn, ctx, still_png=still.content,
                detect_call=lambda png, prompt: signage.call_gemini_detect(
                    session, gemini_auth["access_token"], gemini_auth["project_id"], png, prompt),
            )
        raise ValueError(f"Unknown signage job {event['signage']!r}")
    except Exception as e:
        logger.exception("Signage job %s failed for article %s", event.get("signage"), article_id)
        conn.rollback()
        signage.update_signage(conn, article_id, status="failed", job_started_at=None, error=str(e)[:500])
        return {"article_id": article_id, "failed": True, "error": str(e)[:500]}


ANNOUNCEMENT_THEME_PROMPT = """Bowling ball: {ball}

Manufacturer's description:
{description}

In 1-2 sentences, describe a distinctive visual backdrop/scene concept a product photographer could use for
this ball, grounded in what the ball's OWN NAME and branding evoke -- e.g. "Black Widow" -> a spiderweb draped
across the backdrop; "Fallout" -> a post-apocalyptic wasteland. Naming a concrete creature, object or symbol the
name evokes is encouraged; a mood/color treatment is fine too. No people, no text, no bowling alley crowds.
Reply with ONLY the scene description."""


# Logo check (runbook 6de). Al, on the first live Hammer Reckoning feed
# image: "It looks like one of them changed the logo on the ball which is
# not usable" -- Gemini added a hammer-head icon and redrew the wordmark.
# Each generated image is compared against the OFFICIAL product photo by
# Claude Sonnet 4.6 (the same model and IAM grant as the signage hole check,
# 6cx); on the Reckoning pair it rejected the redrawn feed image ("adds a
# hammer icon and alters the logo layout/style") and passed the product
# shot. A rejected image is re-made, up to ANNOUNCEMENT_IMAGE_ATTEMPTS.
LOGO_CHECK_MODEL_ID = "global.anthropic.claude-sonnet-4-6"
ANNOUNCEMENT_IMAGE_ATTEMPTS = 3
SCENE_BACKGROUND_PROMPT = (
    "The LAST image is a generated pro shop scene with {n} bowling balls on the counter in front. {refs}"
    "Look ONLY at the BOWLING BALLS behind the counter (on shelves or a ball display); other merchandise such as "
    "bags and accessories is fine. Is any background bowling ball NOT one of the reference balls -- a made-up "
    "design, colorway or logo? Blurred is fine if it plainly IS one of the reference balls. Respond with ONLY this "
    "JSON: "
    '{{"only_reference_products": true|false, "note": "<15 words max>"}}'
)


def check_scene_background(shelf_raws: list, scene_png: bytes, n_balls: int, bedrock_client) -> tuple:
    """Runbook 6fv (Al: "if you are going to put products on the shelves
    behind them pull it from the poducts on the site. don't make things
    up", then "the rest of the products were fine" -- it was the invented
    balls): (ok, note) -- ok when every bowling ball in the background is
    one of the display references. Like check_logo_matches, an
    unavailable check counts as a pass rather than blocking the run."""
    try:
        content = []
        for i, raw in enumerate(shelf_raws, start=1):
            content += [{"type": "text", "text": f"Reference product {i}:"},
                        {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": _jpeg_b64(raw, 384)}}]
        refs = (f"The {len(shelf_raws)} images before it are the only bowling balls allowed in the background. "
                if shelf_raws else "NO bowling balls at all are allowed in the background -- any ball behind the "
                                   "counter, however blurred, fails. ")
        content += [{"type": "text", "text": "Scene:"},
                    {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": _jpeg_b64(scene_png)}},
                    {"type": "text", "text": SCENE_BACKGROUND_PROMPT.format(n=n_balls, refs=refs)}]
        body = json.dumps({"anthropic_version": "bedrock-2023-05-31", "max_tokens": 300,
                           "messages": [{"role": "user", "content": content}]})
        resp = bedrock_client.invoke_model(modelId=LOGO_CHECK_MODEL_ID, contentType="application/json",
                                           accept="application/json", body=body)
        text = json.loads(resp["body"].read())["content"][0]["text"]
        d = json.loads(re.findall(r"\{[^{}]*\}", text)[-1])
        return bool(d.get("only_reference_products")), str(d.get("note") or "")[:120]
    except Exception:
        logger.exception("SCENE BACKGROUND CHECK FAILED -- treating the scene as a pass")
        return True, "check unavailable"


LOGO_CHECK_PROMPT = (
    "Image 1 is the OFFICIAL product photo of a bowling ball. Image 2 is a generated marketing image that must show "
    "this exact same ball. Compare ONLY the ball's printed logo/graphics (the brand name, the ball name, any icon or "
    "artwork printed on the ball): is it the SAME as in image 1 -- same words spelled the same, same lettering style, "
    "same layout and arrangement, same colors, and NOTHING added or removed (e.g. an extra icon, a different brand "
    "mark, a re-drawn wordmark)? Small differences from perspective, lighting or the ball's angle are fine. Also say "
    "no if the ball's cover colors/pattern clearly differ. Respond with ONLY this JSON: "
    '{"same_logo": true|false, "note": "<15 words max>"}'
)


def _jpeg_b64(image_bytes: bytes, size: int = 768) -> str:
    import io

    from PIL import Image

    im = Image.open(io.BytesIO(image_bytes)).convert("RGB")
    im.thumbnail((size, size))
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=90)
    return base64.b64encode(buf.getvalue()).decode()


def check_logo_matches(reference_bytes: bytes, generated_png: bytes, bedrock_client) -> tuple:
    """-> (same_logo, note). A checker failure counts as a match (logged) so
    it can never block images on its own -- same rule as the hole check."""
    try:
        body = json.dumps({"anthropic_version": "bedrock-2023-05-31", "max_tokens": 300, "messages": [{
            "role": "user", "content": [
                {"type": "text", "text": "Image 1:"},
                {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                             "data": _jpeg_b64(reference_bytes)}},
                {"type": "text", "text": "Image 2:"},
                {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                             "data": _jpeg_b64(generated_png)}},
                {"type": "text", "text": LOGO_CHECK_PROMPT}]}]})
        resp = bedrock_client.invoke_model(modelId=LOGO_CHECK_MODEL_ID, contentType="application/json",
                                           accept="application/json", body=body)
        text = json.loads(resp["body"].read())["content"][0]["text"]
        d = json.loads(re.findall(r"\{[^{}]*\}", text)[-1])
        return bool(d.get("same_logo")), str(d.get("note") or "")[:120]
    except Exception:  # noqa: BLE001
        logger.exception("LOGO CHECK FAILED -- treating the image as a match")
        return True, "check unavailable"


# Ball COLOR check (runbook 6gq). The Hammer brand-store session found the
# live Blacklist hero's BLACKLIST and HAMMER engraving turned into copper
# outlines (Hammer's accent) and the 16:9's purple pearl much brighter;
# Brunswick's shop scene had Fury's white logo turned red. All of them had
# passed check_logo_matches, whose one line about color ("same colors")
# sits among shape and layout questions -- a copper outline is still the
# same words in the same layout. Al's rule: "the ball keeps the photo's
# colors; the palette goes only on the background, rim light and glow."
# This asks only about color, tells the checker which light to ignore, and
# names the failures seen. Like the other checks, an unavailable checker is
# a pass (logged) -- every draw is a preview Al approves now (6gq).
BALL_COLOR_CHECK_PROMPT = (
    "Image 1 is the OFFICIAL product photo of a bowling ball. Image 2 is a generated marketing image that must show "
    "this exact same ball, lit in a studio whose backdrop, rim light and glow use a brand color. Judge ONLY the "
    "ball's own colors; ignore colored light falling on the ball's outermost edge and anything off the ball. "
    "(1) Every printed or engraved logo, word and graphic on the ball: is each the SAME color as in image 1? A white, "
    "silver or black logo that became gold, copper, red, purple or any other color, or solid lettering that became "
    "a colored outline, is a NO. (2) The cover: the same hues and the same pearl or solid look, not clearly brighter, "
    "more saturated or shifted toward another color? Respond with ONLY this JSON: "
    '{"colors_match": true|false, "note": "<15 words max>"}'
)


def check_ball_colors(reference_bytes: bytes, generated_png: bytes, bedrock_client) -> tuple:
    """-> (colors_match, note). Runbook 6gq; see BALL_COLOR_CHECK_PROMPT."""
    try:
        body = json.dumps({"anthropic_version": "bedrock-2023-05-31", "max_tokens": 300, "messages": [{
            "role": "user", "content": [
                {"type": "text", "text": "Image 1:"},
                {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                             "data": _jpeg_b64(reference_bytes)}},
                {"type": "text", "text": "Image 2:"},
                {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                             "data": _jpeg_b64(generated_png)}},
                {"type": "text", "text": BALL_COLOR_CHECK_PROMPT}]}]})
        resp = bedrock_client.invoke_model(modelId=LOGO_CHECK_MODEL_ID, contentType="application/json",
                                           accept="application/json", body=body)
        text = json.loads(resp["body"].read())["content"][0]["text"]
        d = json.loads(re.findall(r"\{[^{}]*\}", text)[-1])
        return bool(d.get("colors_match")), str(d.get("note") or "")[:120]
    except Exception:  # noqa: BLE001
        logger.exception("BALL COLOR CHECK FAILED -- treating the image as a match")
        return True, "check unavailable"


# Logo SIZE check (runbook 6dg). Al, on the remade Reckoning feed image:
# "think it scaled the logo up which is also not ideal" -- the design check
# above passed it (same words/style/layout/colors), but the wordmark spanned
# ~0.77 of the ball's width vs 0.52 on the official photo. Asking Sonnet to
# estimate sizes was useless (it said 38% for that image), so this MEASURES:
# Gemini's object detection boxes the ball and the logo in both images
# (deterministic -- identical numbers on repeat runs) and compares logo
# width / ball width. More than LOGO_SCALE_TOLERANCE off the official photo
# = rejected. On the Reckoning images: new feed +49% (rejected), product
# shots -1% and -16% (kept).
LOGO_SCALE_TOLERANCE = 0.20
LOGO_BOX_PROMPT = (
    'Detect two things: (1) the bowling ball, label "ball"; (2) the printed logo on the ball -- the whole brand + '
    'ball name wordmark together as one box -- label "logo". Output a JSON list of objects with "box_2d" '
    '[ymin, xmin, ymax, xmax] normalized to 0-1000 and "label".'
)


def measure_ball_and_logo(image_bytes: bytes, detect_call) -> tuple:
    """-> (logo width / ball width, ball width / image width), either None
    if it can't be measured. One Gemini detection call for both."""
    import io

    from PIL import Image

    try:
        im = Image.open(io.BytesIO(image_bytes)).convert("RGB")
        buf = io.BytesIO()
        im.save(buf, "PNG")
        boxes = json.loads(re.search(r"\[.*\]", detect_call(buf.getvalue(), LOGO_BOX_PROMPT), re.S).group(0))
        by_label = {str(b.get("label", "")).lower(): b["box_2d"] for b in boxes}
    except Exception:  # noqa: BLE001 -- measurement is best-effort
        logger.exception("logo size measurement failed")
        return None, None
    ball = by_label.get("ball")
    logo = by_label.get("logo")
    ball_frac = (ball[3] - ball[1]) / 1000 if ball else None
    logo_ratio = ((logo[3] - logo[1]) / (ball[3] - ball[1])) if (ball and logo and ball[3] > ball[1]) else None
    return logo_ratio, ball_frac


def logo_width_ratio(image_bytes: bytes, detect_call):
    """Logo width / ball width (pixels), or None if it can't be measured.
    detect_call(png, prompt) -> Gemini's JSON text (signage.call_gemini_detect)."""
    return measure_ball_and_logo(image_bytes, detect_call)[0]


# Feed image ball size (runbook 6dh). Al, agreeing the Reckoning feed image
# put the ball too small in a big hall (~a quarter of the frame): "lets keep
# the ball large and more prominent". The feed prompt asks for the ball at
# ~55-65% of the square's width (build_gemini_scene_prompt(feed_square=True));
# this measures it (same detection call as the logo size) and re-makes a
# feed image whose ball is under MIN_FEED_BALL_FRACTION of the frame width.
MIN_FEED_BALL_FRACTION = 0.45
# Product shot ball size (runbook 6dk). Al: "add the size backstop to the
# product shot too" -- live Reckoning product shots came out at 74% and then
# 44% of the frame width. Re-made outside this range, for the announcement
# product shot AND article product_shot candidates (the same prompt and
# catalog standard). The upper bound is 0.85, not the prompt's nominal 65%:
# measuring the 12 most recent article product shots Al had already picked,
# five sat at ~0.80 (Raptor Pursuit, Covert Revolt, NU Blue Hammer...) and
# look like good, bold catalog shots -- a 0.75 ceiling would have rejected
# half of them. What the backstop catches: too-small balls (Reckoning 0.44,
# Crimson Jackal 0.45) and extreme close-ups that crop the ball.
PRODUCT_SHOT_BALL_RANGE = (0.50, 0.85)


def logo_size_ok(reference_ratio, image_bytes: bytes, detect_call, min_ball_fraction=None,
                 max_ball_fraction=None) -> tuple:
    """-> (ok, note). Checks the logo's size against the official photo
    and, when given, that the ball's width is within [min, max] of the
    frame width (feed image: a floor; product shot: a range). Unmeasurable
    counts as ok."""
    ratio, ball_frac = measure_ball_and_logo(image_bytes, detect_call)
    if min_ball_fraction and ball_frac is not None and ball_frac < min_ball_fraction:
        return False, f"ball only {ball_frac:.0%} of the frame width"
    if max_ball_fraction and ball_frac is not None and ball_frac > max_ball_fraction:
        return False, f"ball {ball_frac:.0%} of the frame width -- too big"
    if not reference_ratio:
        return True, "no reference size"
    if not ratio:
        return True, "size unmeasured"
    change = ratio / reference_ratio - 1
    return abs(change) <= LOGO_SCALE_TOLERANCE, f"logo size {change:+.0%} vs the official photo"


def gemini_detect_call(gemini_auth: dict, session):
    import signage

    return lambda png, prompt: signage.call_gemini_detect(session, gemini_auth["access_token"],
                                                          gemini_auth["project_id"], png, prompt)


def run_announcement_job(conn, event, *, s3_client, bedrock_client, model_id, gemini_auth, gemini_model_id,
                         image_bucket):
    """{"announcement": "images", "product_id"} from admin_api (runbook 6dd,
    migration 048): the square themed feed image + the square clean product
    shot for a new ball's announcement posts, built like the article's
    action/product shots but from the MANUFACTURER'S description (there's
    no article yet -- Al: "so we can get social out as soon as they are
    announced before there are videos to generate an article"). The visual
    theme comes from the name + description (one Haiku call), the same idea
    as the article's visual_theme. Any failure marks the row 'failed'."""
    import uuid

    product_id = event["product_id"]

    def save(**fields):
        cols = list(fields)
        with conn.cursor() as cur:
            cur.execute(
                f"insert into product_announcements (product_id, {', '.join(cols)}, updated_at) "
                f"values (%s, {', '.join(['%s'] * len(cols))}, now()) on conflict (product_id) do update set "
                + ", ".join(f"{c} = excluded.{c}" for c in cols) + ", updated_at = now()",
                [product_id, *fields.values()],
            )
        conn.commit()

    try:
        if not gemini_auth:
            raise RuntimeError("Google (Vertex AI) credentials aren't configured on this deployment")
        product = fetch_product_content(conn, product_id)
        description = (product.get("description") or "").strip()
        if not description:
            raise RuntimeError("This ball has no manufacturer description yet")
        ball = f"{product.get('brand_name') or ''} {product.get('name') or ''}".strip()
        body = json.dumps({"anthropic_version": "bedrock-2023-05-31", "max_tokens": 200, "messages": [
            {"role": "user", "content": ANNOUNCEMENT_THEME_PROMPT.format(ball=ball, description=description[:2000])}]})
        resp = bedrock_client.invoke_model(modelId=model_id, contentType="application/json",
                                           accept="application/json", body=body)
        theme = json.loads(resp["body"].read())["content"][0]["text"].strip()[:400]

        raw = fetch_reference_image_bytes(fetch_reference_image_url(conn, product_id))
        reference_b64 = _reference_image_to_base64_png(raw)
        fill = estimate_ball_frame_fill_ratio(raw)
        session = get_gemini_requests_session()
        stub_article = {"visual_theme": theme}
        run = uuid.uuid4().hex[:8]
        out = {}
        rejected = []
        detect = gemini_detect_call(gemini_auth, session)
        reference_ratio = logo_width_ratio(raw, detect)
        for variant, slot in (("action_shot", "feed"), ("product_shot", "product")):
            prompt = build_gemini_scene_prompt(product, stub_article, variant, fill, feed_square=(slot == "feed"))
            good = None
            for attempt in range(ANNOUNCEMENT_IMAGE_ATTEMPTS):
                try:
                    png = call_gemini_for_image(gemini_auth, gemini_model_id, prompt, reference_b64, "1:1",
                                                session=session)
                except Exception:  # Gemini 429s under load (runbook 6dd) -- a used try
                    logger.exception("announcement %s image attempt %d failed for %s", slot, attempt + 1, product_id)
                    time.sleep(8)
                    continue
                same, note = check_logo_matches(raw, png, bedrock_client)
                if same:
                    lo, hi = (MIN_FEED_BALL_FRACTION, None) if slot == "feed" else PRODUCT_SHOT_BALL_RANGE
                    same, note = logo_size_ok(reference_ratio, png, detect, lo, hi)
                logger.info("announcement %s attempt %d for %s: same_logo=%s (%s)", slot, attempt + 1, product_id,
                            same, note)
                if same:
                    good = png
                    break
            if good is None:
                rejected.append(slot)
                continue
            key = f"article-images/{product_id}/announcement/{slot}_{run}.png"
            s3_client.put_object(Bucket=image_bucket, Key=key, Body=good, ContentType="image/png")
            out[f"{slot}_image_key"] = key
            out[f"{slot}_image_url"] = f"https://{image_bucket}.s3.amazonaws.com/{key}"
        if not out:
            raise RuntimeError("Neither image kept the ball's real logo (or Gemini was busy) -- try Remake images "
                               "again in a few minutes")
        note = None
        if rejected:
            note = (f"The {' and '.join(rejected)} image kept coming out wrong (logo design or size, or the ball's "
                    "size in the frame), so it wasn't replaced -- Remake images to try again")
        save(**out, visual_theme=theme, image_status="ready", image_job_started_at=None, image_error=note,
             images_generated_at=datetime.datetime.now(datetime.timezone.utc))
        return {"product_id": product_id, **out}
    except Exception as e:
        logger.exception("Announcement images failed for product %s", product_id)
        conn.rollback()
        save(image_status="failed", image_job_started_at=None, image_error=str(e)[:500])
        return {"product_id": product_id, "failed": True, "error": str(e)[:500]}


def run_brand_art_job(conn, event, *, s3_client, bedrock_client, gemini_auth, gemini_model_id, image_bucket,
                      lambda_client=None, function_name=None, bedrock_removebg_client=None):
    """{"brand_art": "dispatch"} (daily schedule) or {"brand_art": "run",
    "task_id", "slots"?, "trigger"?} (admin "Rerun now", or dispatch's own
    async invoke) -- see brand_art.py's docstring (runbook 6fq). This
    function only builds brand_art's dependencies from what the handler
    already has: S3 at the fixed brand-art/ keys, the BigCommerce catalog
    GET, the brand-site listing fetch, and the ball product hero on the
    existing Gemini product-shot pipeline (build_gemini_scene_prompt +
    call_gemini_for_image + check_logo_matches + logo_size_ok, as
    run_announcement_job uses them)."""
    import boto3
    import requests

    import brand_art

    session = get_gemini_requests_session()

    def fetch_bytes(url):
        r = requests.get(url, headers={"User-Agent": "bowling-scraper/1.0"}, timeout=30)
        r.raise_for_status()
        return r.content

    def fetch_html(url):
        r = requests.get(url, headers={"User-Agent": "bowling-scraper/1.0"}, timeout=30)
        r.raise_for_status()
        return r.text

    def put_object(key, body, content_type, cache_control):
        s3_client.put_object(Bucket=image_bucket, Key=key, Body=body, ContentType=content_type,
                             CacheControl=cache_control)

    bc_get = None
    bc_secret = os.environ.get("BIGCOMMERCE_SECRET_ARN")
    if bc_secret:
        creds = json.loads(boto3.client("secretsmanager").get_secret_value(SecretId=bc_secret)["SecretString"])
        bc_session = requests.Session()
        bc_session.headers.update({"X-Auth-Token": creds["auth_token"], "Accept": "application/json"})

        def bc_get(path, params):
            url = f"https://api.bigcommerce.com/stores/{creds['store_hash']}{path}"
            for _ in range(5):
                r = bc_session.get(url, params=params, timeout=60)
                if r.status_code == 429:  # same wait-out as the link script
                    time.sleep(float(r.headers.get("X-Rate-Limit-Time-Reset-Ms", 2000)) / 1000)
                    continue
                r.raise_for_status()
                return r.json()
            r.raise_for_status()

    gemini = None
    if gemini_auth:
        detect = gemini_detect_call(gemini_auth, session)

        def gemini(product_id, raw, theme, no_text, aspect):
            product = fetch_product_content(conn, product_id) or {}
            prompt = build_gemini_scene_prompt(product, {"visual_theme": theme}, "product_shot",
                                               estimate_ball_frame_fill_ratio(raw)) + no_text
            png = call_gemini_for_image(gemini_auth, gemini_model_id, prompt, _reference_image_to_base64_png(raw),
                                        aspect, session=session, image_size="2K")
            same, note = check_logo_matches(raw, png, bedrock_client)
            if same:
                # Runbook 6gq: the ball keeps the photo's colors.
                same, note = check_ball_colors(raw, png, bedrock_client)
            if same:
                # PRODUCT_SHOT_BALL_RANGE is the ball's share of the frame
                # WIDTH for a square shot. A hero is wider than it is tall,
                # so the same framing is a smaller share of the width (a
                # ball filling most of a 16:9 frame's height is ~46% of its
                # width -- every 16:9 attempt failed on this on 2026-11-02).
                # Scale the range by height/width; the logo-to-ball
                # proportion check inside logo_size_ok is unchanged.
                w, h = (int(x) for x in aspect.split(":"))
                lo, hi = (r * h / w for r in PRODUCT_SHOT_BALL_RANGE)
                same, note = logo_size_ok(logo_width_ratio(raw, detect), png, detect, lo, hi)
            logger.info("brand-art hero for %s (%s): logo ok=%s (%s)", product_id, aspect, same, note)
            return png if same else None

    gemini_scene = None
    if gemini_auth:
        def gemini_scene(raws, shelf_raws, prompt, aspect):
            # Runbook 6fv: every ball's and shelf product's real photo as a
            # reference; every ball's logo checked against its own photo, and
            # the shelves checked for anything that isn't one of the shelf
            # products ("don't make things up"). One miss discards it.
            refs = [_reference_image_to_base64_png(r) for r in list(raws) + list(shelf_raws)]
            png = call_gemini_for_image(gemini_auth, gemini_model_id, prompt, refs[0], aspect, session=session,
                                        image_size="2K", extra_reference_images_b64=refs[1:])
            # Only the front balls are in focus (Al: "the focal depth short
            # so they start to blur after the first or second ball"), so
            # only their logos can be checked; the blurred ones are still
            # carried over from their own reference photos.
            import brand_art
            for i, raw in enumerate(raws[:brand_art.SCENE_SHARP_BALLS]):
                same, note = check_logo_matches(raw, png, bedrock_client)
                logger.info("brand-art scene (%s) ball %d: logo ok=%s (%s)", aspect, i + 1, same, note)
                if not same:
                    return None
                # Runbook 6gq: Brunswick's scene had Fury's white logo red.
                same, note = check_ball_colors(raw, png, bedrock_client)
                logger.info("brand-art scene (%s) ball %d: colors ok=%s (%s)", aspect, i + 1, same, note)
                if not same:
                    return None
            ok, note = check_scene_background(shelf_raws, png, len(raws), bedrock_client)
            logger.info("brand-art scene (%s) shelves: ok=%s (%s)", aspect, ok, note)
            return png if ok else None

    remove_bg = None
    if bedrock_removebg_client is not None:
        removebg_model_id = os.environ.get("BEDROCK_REMOVEBG_MODEL_ID", DEFAULT_BEDROCK_REMOVE_BG_MODEL_ID)

        def remove_bg(image_bytes):
            # The same Stability Remove Background call the article
            # pipeline's cut-outs use (runbook 6fq: bag handles).
            return call_bedrock_remove_background(bedrock_removebg_client, removebg_model_id,
                                                  _reference_image_to_base64_png(image_bytes))

    invalidate = None
    distribution_id = os.environ.get("IMAGE_CDN_DISTRIBUTION_ID")
    if distribution_id:
        def invalidate(path):
            # Runbook 6ge: a redraw replaces the image behind a stable URL,
            # so the CDN's cached copies (every ?w= size) are cleared.
            boto3.client("cloudfront").create_invalidation(
                DistributionId=distribution_id,
                InvalidationBatch={"Paths": {"Quantity": 1, "Items": [path]},
                                   "CallerReference": f"brand-art-{path}-{time.time()}"})

    deps = {"fetch_bytes": fetch_bytes, "fetch_html": fetch_html, "put_object": put_object, "bc_get": bc_get,
            "gemini": gemini, "remove_bg": remove_bg, "gemini_scene": gemini_scene, "invalidate": invalidate}

    def invoke_run(queue):
        """Start the first queued run; it carries the rest (runbook 6gc:
        one brand at a time, so Gemini isn't asked for every brand's heroes
        at once)."""
        if not queue:
            return
        first, rest = queue[0], queue[1:]
        payload = {"brand_art": "run", **first, "queue": rest}
        if lambda_client and function_name:
            lambda_client.invoke(FunctionName=function_name, InvocationType="Event",
                                 Payload=json.dumps(payload).encode())
        else:  # local runs: draw inline, one after another
            for r in queue:
                brand_art.run_task(conn, r["task_id"], deps, r.get("slots"), r.get("trigger") or "manual",
                                   r.get("triggers_by_slot"))

    if event["brand_art"] == "dispatch":
        return brand_art.dispatch(conn, deps, invoke_run)
    try:
        return brand_art.run_task(conn, event["task_id"], deps, event.get("slots"), event.get("trigger") or "manual",
                                  event.get("triggers_by_slot"))
    finally:
        # The next brand in the queue starts whether this one succeeded or not.
        invoke_run(event.get("queue") or [])


def handler(event, context):
    """Two shapes: {} / {"batch": true} runs the scheduled catalog-wide
    sweep (see list_products_needing_article -- only products with no
    existing article row); {"product_id": "..."} is the on-demand,
    admin-triggered single-product (re)generate, invoked directly by
    AdminApiFunction (see admin_api.queue_article_generation) -- same
    "batch job also accepts a direct manual/admin invoke" shape this
    project already uses for VideoDiscoveryFunction and Video
    TranscriptFetcherFunction. Both paths pass s3_client/bedrock_image_
    client/bedrock_removebg_client/gemini_auth/image_model_id/
    removebg_model_id/gemini_model_id/image_bucket through to generate_
    article_for_product so images generate automatically alongside the
    text by default (Al's original "Both image types, automatically with
    the article" answer). bedrock_image_client/bedrock_removebg_client
    are each constructed with their own explicit region_name (BEDROCK_
    IMAGE_REGION, BEDROCK_REMOVEBG_REGION respectively), separate from
    bedrock_client's own default-Region construction AND from each
    other -- see this module's docstring for why.

    v7 (2026-09-05): the on-demand {"product_id": ...} path also reads
    optional "regenerate_text"/"regenerate_images" booleans off the
    event (both default True when absent, so admin_api.queue_article_
    generation's original combined trigger -- and any caller that
    predates this change -- is byte-for-byte unaffected) and threads
    them straight through to generate_article_for_product, which is
    where the actual decoupled-write behavior lives (see its own v7
    docstring for what each flag combination does). The batch sweep path
    below never reads/passes these -- a scheduled catalog-wide run
    always wants both halves, same as before this change.

    v8 (2026-09-06), see "INVOCATION CAP" in this module's own docstring:
    the batch sweep path ({}/{"batch": true}) now caps how many eligible
    products it fetches via list_products_needing_article's max_products,
    read from MAX_PRODUCTS_PER_INVOCATION (falls back to DEFAULT_MAX_
    PRODUCTS_PER_INVOCATION when unset) -- or an explicit event["limit"]
    when one is passed, letting a manual invoke override the scheduled
    default for deliberate backlog catch-up. The on-demand {"product_id":
    ...} path above is unaffected -- it already only ever handles exactly
    one product.

    v8 (2026-09-07): the on-demand {"product_id": ...} path also reads an
    optional "image_variants" list off the event (e.g. ["action_shot"]),
    threaded through as generate_article_for_product's own image_variants
    tuple -- see that function's own v8 docstring. Absent/empty defaults
    to both variants, same as before this change. The batch sweep path
    never reads this either, same reasoning as regenerate_text/images
    above: a scheduled run always wants every variant a product needs.

    gemini_auth (v5, see this module's own docstring for the full v4->v5
    ADC/Vertex-AI switch) is built here, not passed straight from a
    secret the way the rest of this function's config is: the service
    account's whole JSON key is fetched once from Secrets Manager
    (GEMINI_SERVICE_ACCOUNT_SECRET_ARN, replacing v4's GEMINI_API_KEY_
    SECRET_ARN -- same "fetch once via boto3 secretsmanager, never
    hardcoded" convention get_db_connection already uses for DB
    credentials, except this secret's JSON *is* the service-account key
    file verbatim, not a wrapper around one field), then mint_gemini_
    access_token exchanges it for a short-lived Bearer token, and that
    token plus the key's own project_id field plus GEMINI_REGION (the
    Vertex AI location -- NOT in the key file, since a service account
    isn't tied to one Region) are bundled into the gemini_auth dict
    threaded through to generate_article_for_product. If IMAGE_BUCKET or
    GEMINI_SERVICE_ACCOUNT_SECRET_ARN isn't configured on a given
    deployment, or the secret fetch/token mint fails for any reason, the
    corresponding value is falsy/None and generate_article_for_product's
    own image branch is skipped entirely (it requires ALL eight image-
    related arguments), same defensive "not configured -> soft no-op"
    posture admin_api.queue_article_generation already uses for the text
    function name."""
    import boto3

    bedrock_client = boto3.client("bedrock-runtime")
    image_region = os.environ.get("BEDROCK_IMAGE_REGION", DEFAULT_BEDROCK_IMAGE_REGION)
    bedrock_image_client = boto3.client("bedrock-runtime", region_name=image_region)
    removebg_region = os.environ.get("BEDROCK_REMOVEBG_REGION", DEFAULT_BEDROCK_REMOVE_BG_REGION)
    bedrock_removebg_client = boto3.client("bedrock-runtime", region_name=removebg_region)
    s3_client = boto3.client("s3")
    model_id = os.environ.get("BEDROCK_MODEL_ID", DEFAULT_BEDROCK_MODEL_ID)
    image_model_id = os.environ.get("BEDROCK_IMAGE_MODEL_ID", DEFAULT_BEDROCK_IMAGE_MODEL_ID)
    removebg_model_id = os.environ.get("BEDROCK_REMOVEBG_MODEL_ID", DEFAULT_BEDROCK_REMOVE_BG_MODEL_ID)
    gemini_model_id = os.environ.get("GEMINI_IMAGE_MODEL_ID", DEFAULT_GEMINI_IMAGE_MODEL_ID)
    gemini_region = os.environ.get("GEMINI_REGION", DEFAULT_GEMINI_REGION)
    image_bucket = os.environ.get("IMAGE_BUCKET")

    gemini_auth = None
    gemini_secret_arn = os.environ.get("GEMINI_SERVICE_ACCOUNT_SECRET_ARN")
    if gemini_secret_arn:
        try:
            secretsmanager_client = boto3.client("secretsmanager")
            service_account_info = json.loads(
                secretsmanager_client.get_secret_value(SecretId=gemini_secret_arn)["SecretString"]
            )
            access_token = mint_gemini_access_token(service_account_info)
            gemini_auth = {
                "access_token": access_token,
                "project_id": service_account_info["project_id"],
                "region": gemini_region,
            }
        except Exception:
            logger.exception("Failed to fetch/mint a Vertex AI access token from the Gemini service-account "
                              "secret (arn=%s) -- Gemini image candidates will be skipped this run",
                              gemini_secret_arn)

    conn = get_db_connection()
    try:
        # Announcement images (runbook 6dd) -- a new ball, no article yet.
        if event.get("announcement") == "images":
            result = run_announcement_job(
                conn, event, s3_client=s3_client, bedrock_client=bedrock_client, model_id=model_id,
                gemini_auth=gemini_auth, gemini_model_id=gemini_model_id, image_bucket=image_bucket,
            )
            return {"statusCode": 200, "body": json.dumps(result, default=str)}

        # In-store signage jobs (runbook 6cn) -- see signage.py.
        if event.get("brand_art"):
            result = run_brand_art_job(
                conn, event, s3_client=s3_client, bedrock_client=bedrock_client, gemini_auth=gemini_auth,
                gemini_model_id=gemini_model_id, image_bucket=image_bucket, lambda_client=boto3.client("lambda"),
                function_name=getattr(context, "function_name", None), bedrock_removebg_client=bedrock_removebg_client,
            )
            return {"statusCode": 200, "body": json.dumps(result, default=str)}
        if event.get("signage"):
            result = run_signage_job(
                conn, event, s3_client=s3_client, bedrock_client=bedrock_client, model_id=model_id,
                gemini_auth=gemini_auth, gemini_model_id=gemini_model_id, image_bucket=image_bucket,
            )
            return {"statusCode": 200, "body": json.dumps(result, default=str)}

        if event.get("learn_video_id"):
            # Video article (migration 040) -- the Learn Videos page's
            # Generate Article button, via admin_api.queue_learn_video_
            # article_generation. Same flags as the product path.
            image_variants = tuple(event["image_variants"]) if event.get("image_variants") else (
                "action_shot", "product_shot",
            )
            try:
                result = generate_article_for_learn_video(
                    conn, bedrock_client, model_id, event["learn_video_id"],
                    s3_client=s3_client, gemini_auth=gemini_auth, gemini_model_id=gemini_model_id,
                    image_bucket=image_bucket,
                    regenerate_text=event.get("regenerate_text", True),
                    regenerate_images=event.get("regenerate_images", True),
                    image_variants=image_variants,
                )
            finally:
                clear_learn_video_generation_status(conn, event["learn_video_id"])
            return {"statusCode": 200, "body": json.dumps({"results": [result]}, default=str)}

        if event.get("image_sweep"):
            # Missing-image second pass (runbook 6dw) -- see
            # sweep_missing_article_images. Scheduled twice a day.
            result = sweep_missing_article_images(
                conn, bedrock_client, model_id, context=context,
                window_hours=int(event.get("window_hours") or IMAGE_SWEEP_WINDOW_HOURS),
                limit=int(event.get("limit") or IMAGE_SWEEP_MAX_PER_RUN),
                s3_client=s3_client, bedrock_image_client=bedrock_image_client,
                bedrock_removebg_client=bedrock_removebg_client, gemini_auth=gemini_auth,
                image_model_id=image_model_id, removebg_model_id=removebg_model_id,
                gemini_model_id=gemini_model_id, image_bucket=image_bucket,
            )
            return {"statusCode": 200, "body": json.dumps(result, default=str)}

        if event.get("product_id"):
            # v8: event["image_variants"], if present, is a JSON list (e.g.
            # ["action_shot"]) -- tuple()'d to match generate_article_for_
            # product's own tuple-typed param. Absent (every pre-v8 caller,
            # and admin_api.queue_article_generation's mode="both"/"text"/
            # "images" payloads, none of which set this key) falls back to
            # both variants, byte-for-byte the pre-v8 default.
            image_variants = tuple(event["image_variants"]) if event.get("image_variants") else (
                "action_shot", "product_shot",
            )
            # 034_product_article_generation_status.sql -- clear the
            # "generating" marker admin_api.queue_article_generation set
            # right before invoking us, whether this call succeeds,
            # raises, or the whole invocation is about to time out. See
            # clear_article_generation_status's own docstring for why
            # this MUST be try/finally, not a plain call after the
            # generate step: a crash here is exactly the case where the
            # UI otherwise gets stuck showing "Generating..." forever.
            try:
                result = generate_article_for_product(
                    conn, bedrock_client, model_id, event["product_id"],
                    s3_client=s3_client, bedrock_image_client=bedrock_image_client,
                    bedrock_removebg_client=bedrock_removebg_client, gemini_auth=gemini_auth,
                    image_model_id=image_model_id, removebg_model_id=removebg_model_id,
                    gemini_model_id=gemini_model_id, image_bucket=image_bucket, force=True,
                    regenerate_text=event.get("regenerate_text", True),
                    regenerate_images=event.get("regenerate_images", True),
                    image_variants=image_variants,
                )
            finally:
                clear_article_generation_status(conn, event["product_id"])
            return {"statusCode": 200, "body": json.dumps({"results": [result]})}

        max_products = int(
            event.get("limit")
            or os.environ.get("MAX_PRODUCTS_PER_INVOCATION", DEFAULT_MAX_PRODUCTS_PER_INVOCATION)
        )
        product_ids = list_products_needing_article(conn, max_products=max_products)
        logger.info("Generating articles for %d product(s) (cap=%d)", len(product_ids), max_products)
        results = []
        for product_id in product_ids:
            try:
                results.append(generate_article_for_product(
                    conn, bedrock_client, model_id, product_id,
                    s3_client=s3_client, bedrock_image_client=bedrock_image_client,
                    bedrock_removebg_client=bedrock_removebg_client, gemini_auth=gemini_auth,
                    image_model_id=image_model_id, removebg_model_id=removebg_model_id,
                    gemini_model_id=gemini_model_id, image_bucket=image_bucket,
                ))
            except Exception:
                logger.exception("Failed to generate article for product_id=%s", product_id)
                results.append({"product_id": product_id, "generated": False, "reason": "error"})

        generated = sum(1 for r in results if r["generated"])
        return {"statusCode": 200, "body": json.dumps({
            "checked": len(product_ids), "generated": generated, "results": results,
        })}
    finally:
        conn.close()
