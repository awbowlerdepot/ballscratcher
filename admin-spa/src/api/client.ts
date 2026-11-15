import { getValidIdToken } from "../auth/cognito";
import type {
  AdminUser,
  BrandStoreDetail,
  BrandStoreSummary,
  PatternDetail,
  PatternEdit,
  PatternSummary,
  Partner,
  PartnerUsage,
  PartnerWithKey,
  Article,
  ArticleListItem,
  ArticleSocialPosts,
  ArticleGenerationStatus,
  ArticleImageCandidate,
  ArticleRegenerateMode,
  ApproveReviewResult,
  BlockedChannel,
  Category,
  CategoryCreateInput,
  CategoryUpdateInput,
  LearnVideo,
  LearnVideoDetail,
  ListLearnVideosParams,
  Brand,
  CatalogDailyMovementHistoryResult,
  Core,
  CoreDetail,
  Coverstock,
  CoverstockDetail,
  CheckPriceResult,
  CreateUserInput,
  CreateUserResult,
  DashboardSummary,
  DeleteProductPriceSourceResult,
  DiscoverPriceSourcesResult,
  DiscoverVideosResult,
  ImageReorderResult,
  ImageUpdateInput,
  ImageUpdateResult,
  ListArticlesParams,
  ListCoresParams,
  ListCoverstocksParams,
  ListPriceSourcesParams,
  ListProductsParams,
  ListReviewQueueParams,
  ListVideoCandidatesParams,
  ManualSeedUrl,
  ManualSeedUrlCreateInput,
  PriceHistoryResult,
  PriceSite,
  PriceSiteCreateInput,
  PriceSiteUpdateInput,
  PriceSourceListResult,
  Product,
  ProductDetail,
  ProductPriceSource,
  ProductPriceSourceCreateInput,
  ProductPriceSourceCreateResult,
  QueueArticleGenerationResult,
  QueueArticleSyncResult,
  ReassignVideoResult,
  RefreshRollupResult,
  RejectReviewResult,
  RescrapeResult,
  ReviewQueueListResult,
  RunUrlDiscoveryResult,
  SelectImageCandidateResult,
  DeleteImageCandidateResult,
  SetPublishedResult,
  SkuStockHistoryResult,
  ReestimatePlotterResult,
  SyncBowlerDepotReconciliationResult,
  UrlDiscoveryTarget,
  VideoCandidateListResult,
  ArticleSignage,
  QueueSignageResult,
  SignageStillSource,
  ProductAnnouncement,
  NewBallForSocial,
} from "./types";

// Unlike consumer-site's PublicApiFunction client, every request here
// needs an Authorization header -- AdminHttpApi is gated by
// admin_api_authorizer's dual-mode check (Cognito ID token here; the 17
// existing automation scripts still use the shared-secret path, see
// src/admin_api_authorizer/app.py). Stripped of a trailing slash for
// the same double-slash reason as consumer-site/src/api/client.ts.
const API_BASE = (import.meta.env.VITE_ADMIN_API_URL ?? "").replace(/\/+$/, "");

if (!API_BASE) {
  // eslint-disable-next-line no-console
  console.error(
    "VITE_ADMIN_API_URL is not set -- copy .env.example to .env.local and fill in the deployed admin API URL.",
  );
}

export class ApiError extends Error {
  status: number;
  constructor(status: number, message: string) {
    super(message);
    this.status = status;
  }
}

async function authHeaders(): Promise<HeadersInit> {
  const token = await getValidIdToken();
  if (!token) {
    // 401 here (rather than letting fetch run without a header) means
    // callers can rely on ApiError.status === 401 to mean "not signed
    // in" uniformly, whether the failure was local (no session) or
    // server-side (session rejected).
    throw new ApiError(401, "Not signed in");
  }
  return { Authorization: `Bearer ${token}`, "Content-Type": "application/json" };
}

async function handleResponse<T>(resp: Response): Promise<T> {
  if (!resp.ok) {
    let detail = resp.statusText;
    try {
      const body = await resp.json();
      detail = body.detail ?? detail;
    } catch {
      // body wasn't JSON -- keep statusText
    }
    throw new ApiError(resp.status, detail);
  }
  return resp.json() as Promise<T>;
}

async function apiGet<T>(path: string, params: Record<string, string | number | boolean | undefined> = {}): Promise<T> {
  const url = new URL(`${API_BASE}${path}`);
  for (const [key, value] of Object.entries(params)) {
    if (value !== undefined && value !== "") {
      url.searchParams.set(key, String(value));
    }
  }
  const headers = await authHeaders();
  const resp = await fetch(url.toString(), { headers });
  return handleResponse<T>(resp);
}

async function apiPost<T>(path: string, body?: unknown): Promise<T> {
  const headers = await authHeaders();
  const resp = await fetch(`${API_BASE}${path}`, {
    method: "POST",
    headers,
    body: body !== undefined ? JSON.stringify(body) : undefined,
  });
  return handleResponse<T>(resp);
}

// Only PATCH /articles/{id}/bigcommerce-sync uses this method so far
// (see set_article_bigcommerce_sync in admin_api/service.py) -- a
// single-boolean toggle, not a review-workflow action, hence PATCH
// rather than a POST .../approve-shaped route.
async function apiPatch<T>(path: string, body: unknown): Promise<T> {
  const headers = await authHeaders();
  const resp = await fetch(`${API_BASE}${path}`, {
    method: "PATCH",
    headers,
    body: JSON.stringify(body),
  });
  return handleResponse<T>(resp);
}

// Only DELETE /price-sites/{id} uses this method so far -- a real hard
// delete (cascades to every product_price_sources/product_price_history
// row pointed at that site, see delete_price_site's own docstring), not
// used anywhere else in this client.
async function apiDelete<T>(path: string): Promise<T> {
  const headers = await authHeaders();
  const resp = await fetch(`${API_BASE}${path}`, { method: "DELETE", headers });
  return handleResponse<T>(resp);
}

export function getDashboardSummary(): Promise<DashboardSummary> {
  return apiGet<DashboardSummary>("/admin/dashboard");
}

// Full history, no query params -- same "fetch once, filter client-side
// per range button" shape as getSkuStockHistory/getPriceHistory below.
export function getCatalogDailyMovementHistory(): Promise<CatalogDailyMovementHistoryResult> {
  return apiGet<CatalogDailyMovementHistoryResult>("/admin/catalog-daily-movement-history");
}

export function listProducts(params: ListProductsParams = {}): Promise<Product[]> {
  return apiGet<{ items: Product[] }>("/products", { ...params }).then((r) => r.items);
}

// Same GET /products as listProducts above, but surfaces the `total`
// field (see admin_api's count_products) instead of discarding it --
// built for ProductsPage.tsx's real page-count/First/Last controls (Al:
// "it doesn't have number of pages and first and last buttons"). Kept
// as a separate function rather than widening listProducts' own return
// type: BatchJobsPage.tsx's whole-catalog paging loop only ever needs a
// bare array (`page.length`, `.concat`) and every existing caller
// already expects one -- no reason to touch a working, widely-used
// function just to add a field only one caller needs.
export interface ProductsPageResult {
  items: Product[];
  total: number;
}

export function listProductsPage(params: ListProductsParams = {}): Promise<ProductsPageResult> {
  return apiGet<ProductsPageResult>("/products", { ...params });
}

export function rescrapeProduct(id: string): Promise<RescrapeResult> {
  return apiPost<RescrapeResult>(`/products/${encodeURIComponent(id)}/rescrape`);
}

// Product detail page (the sub-tabs view) -- get_product's `select p.*`
// plus skus/images/discovered_url/bowlerdepot_matches/bowwwl_matches, see
// ProductDetail's own comment in types.ts.
export function getProduct(id: string): Promise<ProductDetail> {
  return apiGet<ProductDetail>(`/products/${encodeURIComponent(id)}`);
}

// Runbook 6fs: status that re-scrapes can't flip; null clears it.
export function setProductStatusOverride(
  id: string,
  status: "current" | "retired" | null,
  note?: string,
): Promise<{ product_id: string; status: string; status_override: string | null }> {
  return apiPatch(`/products/${encodeURIComponent(id)}/status-override`, { status, note });
}

export function setProductPublished(id: string, published: boolean): Promise<SetPublishedResult> {
  return apiPatch(`/products/${encodeURIComponent(id)}/published`, { published });
}

// "Search for videos again" on the product detail Videos sub-tab -- same
// soft-fail queued/reason convention as rescrapeProduct, see
// service.queue_video_discovery's docstring.
export function discoverVideosForProduct(id: string): Promise<DiscoverVideosResult> {
  return apiPost<DiscoverVideosResult>(`/products/${encodeURIComponent(id)}/discover-videos`);
}

// Batch Jobs tab's "Discover new balls" buttons -- one per *UrlDiscovery
// Function this stack has deployed. list first (renders the buttons),
// run on click (fire-and-forget, same soft-fail queued/reason contract
// as rescrapeProduct/discoverVideosForProduct above).
export function listUrlDiscoveryTargets(): Promise<UrlDiscoveryTarget[]> {
  return apiGet<{ items: UrlDiscoveryTarget[] }>("/url-discovery-targets").then((r) => r.items);
}

export function runUrlDiscovery(target: string): Promise<RunUrlDiscoveryResult> {
  return apiPost<RunUrlDiscoveryResult>(`/url-discovery/${encodeURIComponent(target)}/run`);
}

// Per-image visibility/thumbnail toggles (migration 010) -- product
// detail Overview sub-tab's image cards.
export function updateProductImage(
  productId: string,
  imageId: string,
  input: ImageUpdateInput,
): Promise<ImageUpdateResult> {
  return apiPatch(`/products/${encodeURIComponent(productId)}/images/${encodeURIComponent(imageId)}`, input);
}

// Whole-list reorder (move up/down resubmits the full resulting id list)
// -- see service.reorder_product_images' docstring for why.
export function reorderProductImages(productId: string, imageIds: string[]): Promise<ImageReorderResult> {
  return apiPost<ImageReorderResult>(`/products/${encodeURIComponent(productId)}/images/reorder`, {
    image_ids: imageIds,
  });
}

// This product's own "site setup" for price tracking -- status="all"
// default (pending/approved/rejected together) mirrors the product
// detail view's own default, see list_product_price_sources' docstring.
export function listProductPriceSources(productId: string, status = "all"): Promise<ProductPriceSource[]> {
  return apiGet<{ items: ProductPriceSource[] }>(`/products/${encodeURIComponent(productId)}/price-sources`, {
    status,
  }).then((r) => r.items);
}

// days widened to 3650 by admin-site's own product detail panel (see that
// file's loadProductDetailInto comment) so a chart's range picker can
// filter client-side without a re-fetch per click -- callers here default
// the same way.
export function getPriceHistory(productId: string, days = 3650): Promise<PriceHistoryResult> {
  return apiGet<PriceHistoryResult>(`/products/${encodeURIComponent(productId)}/price-history`, { days });
}

export function getSkuStockHistory(productId: string, days = 3650): Promise<SkuStockHistoryResult> {
  return apiGet<SkuStockHistoryResult>(`/products/${encodeURIComponent(productId)}/sku-stock-history`, { days });
}

// Product detail Pricing sub-tab's own action buttons -- "Find price
// sources"/"Check price now" (mirroring the Videos sub-tab's "search
// again" trigger), the manual-add form, and per-row delete. All three
// hit already-deployed admin_api routes (admin-site's own product-detail
// price tracking section has used them for a while, see
// buildPriceTrackingSection) -- these were simply missing from
// admin-spa's client until ProductDetailPage needed them too.
export function discoverPriceSourcesForProduct(productId: string): Promise<DiscoverPriceSourcesResult> {
  return apiPost<DiscoverPriceSourcesResult>(`/products/${encodeURIComponent(productId)}/discover-price-sources`);
}

export function checkPriceForProduct(productId: string): Promise<CheckPriceResult> {
  return apiPost<CheckPriceResult>(`/products/${encodeURIComponent(productId)}/check-price`);
}

// Batch Jobs tab's "Sync BowlerDepot matches now" button -- see
// queue_bowlerdepot_reconciliation's own docstring for the real incident
// (a newly-added ball's price never getting found) this closes the gap
// on. Catalog-wide, no product_id -- BowlerDepotReconciliationFunction's
// own handler always re-checks every current+published product.
export function syncBowlerDepotReconciliation(): Promise<SyncBowlerDepotReconciliationResult> {
  return apiPost<SyncBowlerDepotReconciliationResult>("/admin/sync-bowlerdepot-reconciliation");
}

// Plotter estimator v3 (DEPLOY_RUNBOOK.md 6bx) -- Al asked for recalculation
// "Only when I click a button", so nothing re-runs this on a schedule.
// Synchronous: one pass over every ball whose position is estimated (or
// missing); chart/manual positions are never touched.
export function reestimatePlotterPositions(): Promise<ReestimatePlotterResult> {
  return apiPost<ReestimatePlotterResult>("/admin/reestimate-plotter-positions");
}

// Manual-override path -- see create_product_price_source's own
// docstring. Immediately approved/source='manual', not a candidate to
// review.
export function createProductPriceSource(
  productId: string,
  input: ProductPriceSourceCreateInput,
): Promise<ProductPriceSourceCreateResult> {
  return apiPost<ProductPriceSourceCreateResult>(`/products/${encodeURIComponent(productId)}/price-sources`, input);
}

// Hard delete -- cascades to that source's own product_price_history
// rows (migration 014's on-delete-cascade), see
// delete_product_price_source's own docstring. Named *Product*PriceSource
// to distinguish from deletePriceSite (the price_sites registry, a
// different resource entirely).
export function deleteProductPriceSource(sourceId: string): Promise<DeleteProductPriceSourceResult> {
  return apiDelete(`/price-sources/${encodeURIComponent(sourceId)}`);
}

export function refreshVideoSummary(id: string): Promise<RefreshRollupResult> {
  return apiPost<RefreshRollupResult>(`/products/${encodeURIComponent(id)}/refresh-video-summary`);
}

// Backs the Manual Seed URLs brand picker on the Batch Jobs page --
// same GET /brands admin-site's own brand-picker dropdowns use.
export function listBrands(): Promise<Brand[]> {
  return apiGet<{ items: Brand[] }>("/brands").then((r) => r.items);
}

export function listReviewQueue(params: ListReviewQueueParams = {}): Promise<ReviewQueueListResult> {
  return apiGet<ReviewQueueListResult>("/review-queue", { ...params });
}

// resolved_by is intentionally omitted -- admin_api's ApproveRequest/
// RejectRequest both make it Optional and fall back to the
// authenticated caller's identity (see get_caller in admin_api/app.py)
// when the client doesn't supply one. There's no field for editing
// proposed_value before approving -- the backend always applies the
// row's stored value as-is (see service.py's build_update_plan).
export function approveReviewItem(id: string): Promise<ApproveReviewResult> {
  return apiPost<ApproveReviewResult>(`/review-queue/${encodeURIComponent(id)}/approve`, {});
}

export function rejectReviewItem(id: string, reason?: string): Promise<RejectReviewResult> {
  return apiPost<RejectReviewResult>(`/review-queue/${encodeURIComponent(id)}/reject`, { reason });
}

export function listVideoCandidates(params: ListVideoCandidatesParams = {}): Promise<VideoCandidateListResult> {
  return apiGet<VideoCandidateListResult>("/video-candidates", { ...params });
}

export function approveVideoCandidate(id: string): Promise<{ video_id: string; status: "approved" }> {
  return apiPost(`/video-candidates/${encodeURIComponent(id)}/approve`, {});
}

export function rejectVideoCandidate(id: string, reason?: string): Promise<{ video_id: string; status: "rejected" }> {
  return apiPost(`/video-candidates/${encodeURIComponent(id)}/reject`, { reason });
}

// No resolved_by/reason param at all -- restore just clears back to
// pending (see POST /video-candidates/{id}/restore in admin_api/app.py).
export function restoreVideoCandidate(id: string): Promise<{ video_id: string; status: "pending" }> {
  return apiPost(`/video-candidates/${encodeURIComponent(id)}/restore`);
}

// Works from any status -- tombstones the origin row as rejected and
// copies/merges onto the target product (see reassign_video_candidate
// in admin_api/service.py).
export function reassignVideoCandidate(id: string, targetProductId: string): Promise<ReassignVideoResult> {
  return apiPost<ReassignVideoResult>(`/video-candidates/${encodeURIComponent(id)}/reassign`, {
    product_id: targetProductId,
  });
}

// Ball-review articles (022_product_articles.sql onward). No
// pending_count on GET /articles -- see the comment on ArticleListItem
// in types.ts.
export function listArticles(params: ListArticlesParams = {}): Promise<ArticleListItem[]> {
  return apiGet<{ items: ArticleListItem[] }>("/articles", { ...params }).then((r) => r.items);
}

export function getArticle(id: string): Promise<Article> {
  return apiGet<Article>(`/articles/${encodeURIComponent(id)}`);
}

// resolved_by omitted, same reasoning as approveReviewItem/
// approveVideoCandidate above. Only a pending article can be
// approved/rejected -- product_articles has no restore endpoint (an
// already-resolved article can only move by being regenerated, which
// resets it to pending -- see approve_article/reject_article's own
// docstrings).
export function approveArticle(id: string): Promise<{ article_id: string; status: "approved" }> {
  return apiPost(`/articles/${encodeURIComponent(id)}/approve`, {});
}

export function rejectArticle(id: string, reason?: string): Promise<{ article_id: string; status: "rejected" }> {
  return apiPost(`/articles/${encodeURIComponent(id)}/reject`, { reason });
}

// Freely reversible admin preference, not a review resolution -- can be
// flipped on/off on an article of any status (see
// set_article_bigcommerce_sync's own docstring).
export function setArticleBigcommerceSync(
  id: string,
  syncToBigcommerce: boolean,
): Promise<{ article_id: string; sync_to_bigcommerce: boolean }> {
  return apiPatch(`/articles/${encodeURIComponent(id)}/bigcommerce-sync`, { sync_to_bigcommerce: syncToBigcommerce });
}

// "Sync now" -- pushes immediately instead of waiting for
// BowlerdepotArticleSyncFunction's hourly schedule. queued:false with a
// reason means ARTICLE_SYNC_FUNCTION_NAME isn't configured on this
// deployment, not an error.
export function syncArticleNow(id: string): Promise<QueueArticleSyncResult> {
  return apiPost<QueueArticleSyncResult>(`/articles/${encodeURIComponent(id)}/sync-to-bigcommerce`);
}

// "Resync" -- overwrites an ALREADY-synced article's live BigCommerce
// post (update, not create). See queue_article_resync's docstring for
// why this exists separately from syncArticleNow.
export function resyncArticleNow(id: string): Promise<QueueArticleSyncResult> {
  return apiPost<QueueArticleSyncResult>(`/articles/${encodeURIComponent(id)}/resync-to-bigcommerce`);
}

// Empty list is a normal state (images never configured, or every
// candidate failed) -- see list_article_image_candidates' own
// docstring.
export function listArticleImageCandidates(articleId: string): Promise<ArticleImageCandidate[]> {
  return apiGet<{ items: ArticleImageCandidate[] }>(`/articles/${encodeURIComponent(articleId)}/image-candidates`).then(
    (r) => r.items,
  );
}

// resolved_by omitted -- accepted by the backend but not persisted
// anywhere (see select_article_image_candidate's own docstring).
export function selectArticleImageCandidate(candidateId: string): Promise<SelectImageCandidateResult> {
  return apiPost<SelectImageCandidateResult>(`/article-image-candidates/${encodeURIComponent(candidateId)}/select`, {});
}

// Al: "can we add support to delete unwanted ai generated images" --
// backend rejects (422) deleting the currently-selected candidate for
// its (article_id, variant) pair, per Al's own immediate follow-up
// ("make it so you cant delete the one currently being used") -- see
// delete_article_image_candidate's docstring in admin_api/service.py.
// Callers should disable/hide the delete action for is_selected
// candidates rather than relying on this rejection at click-time.
export function deleteArticleImageCandidate(candidateId: string): Promise<DeleteImageCandidateResult> {
  return apiDelete<DeleteImageCandidateResult>(`/article-image-candidates/${encodeURIComponent(candidateId)}`);
}

// The original combined "Generate article" trigger -- only path for a
// brand-new article (no existing row yet). mode defaults to "both" on
// the backend.
export function generateArticle(productId: string): Promise<QueueArticleGenerationResult> {
  return apiPost<QueueArticleGenerationResult>(`/products/${encodeURIComponent(productId)}/generate-article`);
}

// Decoupled regenerate -- text-only re-runs the article-text model call
// and leaves existing images untouched; images-only skips the text call
// and generates new image candidates using the EXISTING article text as
// context. Both require an article to already exist (see
// queue_article_generation's own v7 docstring) -- mode is accepted here
// purely for call-site clarity, the actual routing lives server-side on
// which of the two endpoints gets hit.
export function regenerateArticleText(productId: string): Promise<QueueArticleGenerationResult> {
  return apiPost<QueueArticleGenerationResult>(`/products/${encodeURIComponent(productId)}/regenerate-article-text`);
}

export function regenerateArticleImages(productId: string): Promise<QueueArticleGenerationResult> {
  return apiPost<QueueArticleGenerationResult>(`/products/${encodeURIComponent(productId)}/regenerate-article-images`);
}

// Single-variant siblings of regenerateArticleImages (Al: "missing some
// product shots still. can we add the ability to just generate a new
// product or action shot individually") -- each hits its own dedicated
// backend route (mode="action_shot"/"product_shot" server-side, see
// queue_article_generation's own v8 docstring) so only that one shot
// regenerates, leaving the other variant's existing image untouched.
export function regenerateArticleActionShot(productId: string): Promise<QueueArticleGenerationResult> {
  return apiPost<QueueArticleGenerationResult>(
    `/products/${encodeURIComponent(productId)}/regenerate-article-action-shot`,
  );
}

export function regenerateArticleProductShot(productId: string): Promise<QueueArticleGenerationResult> {
  return apiPost<QueueArticleGenerationResult>(
    `/products/${encodeURIComponent(productId)}/regenerate-article-product-shot`,
  );
}

// Kept as a re-export purely so callers importing from client.ts don't
// also need a separate import from types.ts just for this one type.
export type { ArticleRegenerateMode };

// 034_product_article_generation_status.sql -- poll target for
// ProductDetailPage/ArticlesPage while a generation is in flight. Cheap
// on purpose: a single-row lookup, not the full product/article blob
// (see get_product's own comment on why it embeds this same status
// instead of making every page load pay for a second query up front).
export function getArticleGenerationStatus(productId: string): Promise<ArticleGenerationStatus> {
  return apiGet<ArticleGenerationStatus>(`/products/${encodeURIComponent(productId)}/article-generation-status`);
}

// Price Sources -- the discovered-match review queue (product_price_
// sources). Same approve/reject/restore shape as Review Queue/Video
// Candidates/Price Sites' own registry -- see PriceSource's own comment
// in types.ts for why match_confidence is typed as a string enum.
export function listPriceSources(params: ListPriceSourcesParams = {}): Promise<PriceSourceListResult> {
  return apiGet<PriceSourceListResult>("/price-sources", { ...params });
}

// resolved_by omitted, same reasoning as approveReviewItem/
// approveVideoCandidate/approveArticle above.
export function approvePriceSource(id: string): Promise<{ source_id: string; status: "approved" }> {
  return apiPost(`/price-sources/${encodeURIComponent(id)}/approve`, {});
}

export function rejectPriceSource(id: string, reason?: string): Promise<{ source_id: string; status: "rejected" }> {
  return apiPost(`/price-sources/${encodeURIComponent(id)}/reject`, { reason });
}

// No resolved_by/reason param, same as restoreVideoCandidate -- there's
// no decision to attribute when undoing one.
export function restorePriceSource(id: string): Promise<{ source_id: string; status: "pending" }> {
  return apiPost(`/price-sources/${encodeURIComponent(id)}/restore`);
}

// Price Sites -- the retailer registry price_checker's discovery job
// searches. Read-mostly, expected to stay small and change rarely (see
// list_price_sites' own docstring) -- unlike the review-queue functions
// above, this has no bulk/pagination shape at all, matching GET
// /price-sites returning every configured site (active or not) in one
// call.
export function listPriceSites(): Promise<PriceSite[]> {
  return apiGet<{ items: PriceSite[] }>("/price-sites").then((r) => r.items);
}

export function createPriceSite(input: PriceSiteCreateInput): Promise<PriceSite> {
  return apiPost<PriceSite>("/price-sites", input);
}

export function updatePriceSite(id: string, input: PriceSiteUpdateInput): Promise<{ id: string }> {
  return apiPatch(`/price-sites/${encodeURIComponent(id)}`, input);
}

// Hard delete -- cascades to every product_price_sources row (and their
// product_price_history rows) pointed at this site. See
// delete_price_site's own docstring for why this is safe to be final
// unlike a video-candidate-style delete (nothing re-creates a
// price_sites row on its own).
export function deletePriceSite(id: string): Promise<{ id: string }> {
  return apiDelete(`/price-sites/${encodeURIComponent(id)}`);
}

// Cores -- read-only in admin_api (see Core's own comment in types.ts
// for why there's no create/update/delete here).
export function listCores(params: ListCoresParams = {}): Promise<Core[]> {
  return apiGet<{ items: Core[] }>("/cores", { ...params }).then((r) => r.items);
}

export function getCore(id: string): Promise<CoreDetail> {
  return apiGet<CoreDetail>(`/cores/${encodeURIComponent(id)}`);
}

// Coverstocks -- read-only in admin_api, same reasoning as Cores.
export function listCoverstocks(params: ListCoverstocksParams = {}): Promise<Coverstock[]> {
  return apiGet<{ items: Coverstock[] }>("/coverstocks", { ...params }).then((r) => r.items);
}

export function getCoverstock(id: string): Promise<CoverstockDetail> {
  return apiGet<CoverstockDetail>(`/coverstocks/${encodeURIComponent(id)}`);
}

// Learn-site categories (migration 037) -- the Categories page.
export function listCategories(): Promise<Category[]> {
  return apiGet<{ items: Category[] }>("/categories").then((r) => r.items);
}

export function createCategory(input: CategoryCreateInput): Promise<Category> {
  return apiPost<Category>("/categories", input);
}

export function updateCategory(id: string, input: CategoryUpdateInput): Promise<{ id: string }> {
  return apiPatch(`/categories/${encodeURIComponent(id)}`, input);
}

// Refused with a 409 (message in ApiError) while the category still has
// subcategories or articles.
export function deleteCategory(id: string): Promise<{ deleted: boolean; id: string }> {
  return apiDelete(`/categories/${encodeURIComponent(id)}`);
}

// Full ordered list of one sibling group (parentId null = top level).
export function reorderCategories(parentId: string | null, orderedIds: string[]): Promise<{ reordered: number }> {
  return apiPost("/categories/reorder", { parent_id: parentId, ordered_ids: orderedIds });
}

// Learn videos (migration 038) -- the Learn Videos page.
export function listLearnVideos(params: ListLearnVideosParams = {}): Promise<LearnVideo[]> {
  return apiGet<{ items: LearnVideo[] }>("/learn-videos", {
    category_id: params.category_id,
    transcript_status: params.transcript_status,
    limit: params.limit,
    offset: params.offset,
  }).then((r) => r.items);
}

export function getLearnVideo(id: string): Promise<LearnVideoDetail> {
  return apiGet<LearnVideoDetail>(`/learn-videos/${encodeURIComponent(id)}`);
}

// url: any YouTube link or bare video id. 409 if already added, 404 if
// YouTube has no such public video, 422 if it isn't a YouTube link.
export function createLearnVideo(url: string, categoryId: string): Promise<LearnVideo> {
  return apiPost<LearnVideo>("/learn-videos", { url, category_id: categoryId });
}

export function updateLearnVideo(id: string, categoryId: string): Promise<{ id: string }> {
  return apiPatch(`/learn-videos/${encodeURIComponent(id)}`, { category_id: categoryId });
}

export function deleteLearnVideo(id: string): Promise<{ deleted: boolean; id: string }> {
  return apiDelete(`/learn-videos/${encodeURIComponent(id)}`);
}

// In-store signage (migration 045, runbook 6cn). generate/animate/render
// are fire-and-forget -- poll getArticleSignage for status.
export function getArticleSignage(articleId: string): Promise<ArticleSignage> {
  return apiGet<ArticleSignage>(`/articles/${encodeURIComponent(articleId)}/signage`);
}

export function generateArticleSignage(articleId: string, source: SignageStillSource): Promise<QueueSignageResult> {
  return apiPost<QueueSignageResult>(`/articles/${encodeURIComponent(articleId)}/signage/generate`, { source });
}

export function animateArticleSignage(articleId: string): Promise<QueueSignageResult> {
  return apiPost<QueueSignageResult>(`/articles/${encodeURIComponent(articleId)}/signage/animate`);
}

export function renderArticleSignage(articleId: string): Promise<QueueSignageResult> {
  return apiPost<QueueSignageResult>(`/articles/${encodeURIComponent(articleId)}/signage/render`);
}

export function updateArticleSignage(
  articleId: string,
  patch: { selected_still_key?: string; tagline?: string; approved?: boolean },
): Promise<ArticleSignage> {
  return apiPatch<ArticleSignage>(`/articles/${encodeURIComponent(articleId)}/signage`, patch);
}

// Social media posts for an article (migration 042). Generate is
// synchronous (a few seconds); 502 means the model's reply didn't parse --
// try again.
export function generateArticleSocialPosts(
  articleId: string,
): Promise<{ article_id: string; social_posts: ArticleSocialPosts; article_url: string | null }> {
  return apiPost(`/articles/${encodeURIComponent(articleId)}/social-posts/generate`);
}

export function updateArticleSocialPosts(
  articleId: string,
  socialPosts: ArticleSocialPosts,
): Promise<{ article_id: string; social_posts: ArticleSocialPosts }> {
  return apiPatch(`/articles/${encodeURIComponent(articleId)}/social-posts`, { social_posts: socialPosts });
}

// Generate Article for a Learn video (migration 040) -- async, same modes
// as the product article routes. 409 if the video has no transcript yet.
export type ArticleGenerationMode = "both" | "text" | "images" | "action_shot" | "product_shot";

export function generateLearnVideoArticle(
  id: string,
  mode: ArticleGenerationMode = "both",
): Promise<{ queued: boolean; reason?: string; mode?: string }> {
  return apiPost(`/learn-videos/${encodeURIComponent(id)}/generate-article`, { mode });
}

// "Paste transcript" fallback (migration 039): text copied from YouTube's
// "Show transcript" panel. Timestamps are stripped server-side; 422 if
// what's left is too short to be a transcript.
export function setManualLearnVideoTranscript(
  id: string,
  transcript: string,
): Promise<{ id: string; transcript_status: string; transcript_chars: number }> {
  return apiPost(`/learn-videos/${encodeURIComponent(id)}/manual-transcript`, { transcript });
}

// Clears the transcript attempt so the Pi's next daily run tries again.
export function retryLearnVideoTranscript(id: string): Promise<{ id: string }> {
  return apiPost(`/learn-videos/${encodeURIComponent(id)}/retry-transcript`);
}

// Blocked video channels -- admin-curated denylist, see BlockedChannel's
// own comment in types.ts. No update endpoint (a row here IS the
// block) and no pagination (expected to stay a short, hand-curated
// list, same shape as Price Sites).
export function listBlockedChannels(): Promise<BlockedChannel[]> {
  return apiGet<{ items: BlockedChannel[] }>("/blocked-channels").then((r) => r.items);
}

export function createBlockedChannel(channelTitle: string, note?: string): Promise<BlockedChannel> {
  return apiPost<BlockedChannel>("/blocked-channels", { channel_title: channelTitle, note });
}

// Hard delete -- "unblocking" a channel. Its videos become eligible for
// the BigCommerce push again on the next bowlerdepot_video_sync run;
// nothing about their approval status or the video_reviews_summary
// rollup changes.
export function deleteBlockedChannel(id: string): Promise<{ deleted: boolean; id: string }> {
  return apiDelete(`/blocked-channels/${encodeURIComponent(id)}`);
}

// Manual seed URLs -- see ManualSeedUrl's own comment in types.ts.
// Same list/create/delete-only shape as Blocked Channels.
export function listManualSeedUrls(): Promise<ManualSeedUrl[]> {
  return apiGet<{ items: ManualSeedUrl[] }>("/manual-seed-urls").then((r) => r.items);
}

export function createManualSeedUrl(input: ManualSeedUrlCreateInput): Promise<ManualSeedUrl> {
  return apiPost<ManualSeedUrl>("/manual-seed-urls", input);
}

export function deleteManualSeedUrl(id: string): Promise<{ deleted: boolean; id: string }> {
  return apiDelete(`/manual-seed-urls/${encodeURIComponent(id)}`);
}

// User management (Cognito) -- Admins-only on the backend (see
// require_admin_role in admin_api/service.py); UsersPage.tsx also hides
// itself from the nav for anyone whose AuthUser.role isn't "admin", but
// that's a UX nicety, not the security boundary -- an Editor calling
// these directly still gets a 403 from admin_api_authorizer/app.py.
// username below is always an email address (see create_user's own
// docstring on why) -- encodeURIComponent handles the "@".
export function listUsers(): Promise<AdminUser[]> {
  return apiGet<AdminUser[]>("/users");
}

export function createUser(input: CreateUserInput): Promise<CreateUserResult> {
  return apiPost<CreateUserResult>("/users", input);
}

export function setUserGroup(username: string, group: "Admins" | "Editors"): Promise<{ username: string; group: string }> {
  return apiPatch(`/users/${encodeURIComponent(username)}/group`, { group });
}

export function setUserEnabled(username: string, enabled: boolean): Promise<{ username: string; enabled: boolean }> {
  return apiPatch(`/users/${encodeURIComponent(username)}/enabled`, { enabled });
}

export function deleteUser(username: string): Promise<{ username: string; deleted: boolean }> {
  return apiDelete(`/users/${encodeURIComponent(username)}`);
}


// --- Oil pattern catalog (runbook 6ej) ------------------------------------
// Runbook 6ev: server-side filters, sort and paging (~1,340 patterns).
export interface ListPatternsParams {
  review_status?: string;
  search?: string;
  source?: string;
  category?: string;
  series?: string;
  length?: string; // short | medium | long
  oil?: string; // light | medium | heavy
  ratio?: string; // flat | medium | house
  flag?: string; // forward_drop | raise_brush | check_errors | read_failed | no_note
  sort?: string; // attention | updated | name | length | volume | ratio
  limit?: number;
  offset?: number;
  // Slider ranges, inclusive (runbook 6ew).
  length_min?: number;
  length_max?: number;
  oil_min?: number;
  oil_max?: number;
  ratio_min?: number;
  ratio_max?: number;
}

export type PatternRange = { min: number | null; max: number | null };

export interface PatternListResult {
  items: PatternSummary[];
  total: number;
  counts: { pending: number; approved: number; rejected: number };
  series: { series: string; count: number }[];
  ranges: { length: PatternRange; oil: PatternRange; ratio: PatternRange };
}

export function listPatterns(params: ListPatternsParams = {}): Promise<PatternListResult> {
  return apiGet<PatternListResult>("/patterns", { ...params });
}

export function getPattern(id: string): Promise<PatternDetail> {
  return apiGet<PatternDetail>(`/patterns/${encodeURIComponent(id)}`);
}

export function createPattern(input: PatternEdit): Promise<PatternDetail> {
  return apiPost<PatternDetail>("/patterns", input);
}

export function updatePattern(id: string, input: PatternEdit): Promise<PatternDetail> {
  return apiPatch<PatternDetail>(`/patterns/${encodeURIComponent(id)}`, input);
}

// Upload a sheet: a pending pattern + presigned PUT, then the PUT itself
// (straight to the private S3 bucket), then start the OCR reader.
export async function uploadPatternSheet(file: File): Promise<string> {
  const { pattern_id, upload_url, content_type } = await apiPost<{ pattern_id: string; upload_url: string; content_type: string }>(
    "/patterns/uploads",
    { filename: file.name },
  );
  const put = await fetch(upload_url, { method: "PUT", headers: { "Content-Type": content_type }, body: file });
  if (!put.ok) throw new Error(`Upload failed (${put.status})`);
  await apiPost(`/patterns/${encodeURIComponent(pattern_id)}/extract`);
  return pattern_id;
}

export function readPatternSheet(id: string): Promise<{ queued: boolean; reason?: string }> {
  return apiPost(`/patterns/${encodeURIComponent(id)}/extract`);
}

export function approvePattern(id: string): Promise<PatternDetail> {
  return apiPost<PatternDetail>(`/patterns/${encodeURIComponent(id)}/approve`);
}

export function rejectPattern(id: string, note?: string): Promise<PatternDetail> {
  return apiPost<PatternDetail>(`/patterns/${encodeURIComponent(id)}/reject`, { note });
}

// --- Partner API access (runbook 6eg) -----------------------------------
// Admins only (admin_api's _require_admin). create/rotate return the new
// key once; it's never stored anywhere, so the page must show it then.
export function listPartners(): Promise<Partner[]> {
  return apiGet<Partner[]>("/partners");
}

export function getPartnerUsage(): Promise<Record<string, PartnerUsage>> {
  return apiGet<Record<string, PartnerUsage>>("/partners/usage");
}

export function createPartner(input: { name: string; contact?: string; notes?: string }): Promise<PartnerWithKey> {
  return apiPost<PartnerWithKey>("/partners", input);
}

export function rotatePartnerKey(name: string): Promise<PartnerWithKey> {
  return apiPost<PartnerWithKey>(`/partners/${encodeURIComponent(name)}/rotate`, {});
}

export function revokePartner(name: string): Promise<Partner> {
  return apiPost<Partner>(`/partners/${encodeURIComponent(name)}/revoke`, {});
}

export function updatePartner(name: string, input: { contact: string | null; notes: string | null }): Promise<Partner> {
  return apiPatch<Partner>(`/partners/${encodeURIComponent(name)}`, input);
}

// --- Announcement posts + images (migration 048, runbook 6dd) -----------
export function getProductAnnouncement(productId: string): Promise<ProductAnnouncement> {
  return apiGet<ProductAnnouncement>(`/products/${encodeURIComponent(productId)}/announcement`);
}

export function generateAnnouncementPosts(productId: string): Promise<ProductAnnouncement> {
  return apiPost<ProductAnnouncement>(`/products/${encodeURIComponent(productId)}/announcement/posts/generate`);
}

export function updateAnnouncementPosts(productId: string, posts: ArticleSocialPosts): Promise<ProductAnnouncement> {
  return apiPatch<ProductAnnouncement>(`/products/${encodeURIComponent(productId)}/announcement/posts`, {
    social_posts: posts,
  });
}

export function generateAnnouncementImages(productId: string): Promise<{ queued: boolean; reason?: string }> {
  return apiPost<{ queued: boolean; reason?: string }>(
    `/products/${encodeURIComponent(productId)}/announcement/images/generate`,
  );
}

export function listNewBallsForSocial(days = 60): Promise<NewBallForSocial[]> {
  return apiGet<NewBallForSocial[]>("/social/new-balls", { days });
}

// --- Brand stores (runbook 6fq) ---

export function listBrandStores(): Promise<BrandStoreSummary[]> {
  return apiGet<BrandStoreSummary[]>("/brand-stores");
}

export function getBrandStore(taskId: string): Promise<BrandStoreDetail> {
  return apiGet<BrandStoreDetail>(`/brand-stores/${taskId}`);
}

export function updateBrandStore(taskId: string, body: { params?: Record<string, unknown>; enabled?: boolean }): Promise<BrandStoreDetail> {
  return apiPatch<BrandStoreDetail>(`/brand-stores/${taskId}`, body);
}

export function rerunBrandStore(taskId: string, slots?: string[]): Promise<{ queued: boolean; reason?: string }> {
  return apiPost(`/brand-stores/${taskId}/rerun`, slots ? { slots } : {});
}

// Runbook 6gq: a redraw is a preview until it's approved.
export function approveBrandArtPreview(taskId: string, slotKey: string): Promise<BrandStoreDetail> {
  return apiPost<BrandStoreDetail>(`/brand-stores/${taskId}/slots/${slotKey}/approve`, {});
}

export function rejectBrandArtPreview(taskId: string, slotKey: string): Promise<BrandStoreDetail> {
  return apiPost<BrandStoreDetail>(`/brand-stores/${taskId}/slots/${slotKey}/reject`, {});
}

export function addBallToBrandLine(lineId: string, productId: string): Promise<{ ok: boolean }> {
  return apiPost(`/brand-lines/${lineId}/balls`, { product_id: productId });
}

export function removeBallFromBrandLine(lineId: string, productId: string): Promise<{ ok: boolean }> {
  return apiDelete(`/brand-lines/${lineId}/balls/${productId}`);
}
