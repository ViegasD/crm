export type ReviewProvider = "google_business" | "reclame_aqui";

export type ReplyStatus = "draft" | "approved" | "publishing" | "unknown" | "failed" | "submitted"
  | "published" | "provider_rejected" | "published_manually";

export interface ReviewReply {
  revision: string;
  content: string;
  status: ReplyStatus;
  failureCode: string | null;
  verifiedComplaint?: ReviewComplaint;
}

export interface ModerationCompany {
  id: string;
  name: string;
}

export interface ProviderModeration {
  status: string | null;
  reason: string | null;
  requestedAt: string | null;
  respondedAt: string | null;
}

export interface ModerationRequest {
  requestId: string;
  reason: number;
  status: "sending" | "submitted" | "uncertain" | "observed" | "rejected" | "not_seen_confirmed";
  requestedAt: string;
  failureCode: string | null;
  hasEvidence: boolean;
  provider?: ProviderModeration | null;
  canRequest?: boolean;
}

export interface ReviewComplaint {
  publicId: string;
  status: string | null;
  statusId: number;
  updatedAt: string | null;
  canRequestModeration: boolean;
  moderation: ProviderModeration | null;
  interactions: { id: string; type: "consumer" | "company" | "evaluation"; text: string; createdAt: string | null }[];
}

export interface Review {
  id: string;
  provider: ReviewProvider;
  source: "manual" | "official_api";
  externalId: string;
  sourceUrl: string | null;
  providerConsoleUrl: string;
  contentState: "manual" | "live" | "live_required" | "unavailable";
  title: string | null;
  content: string | null;
  authorName: string | null;
  rating: number | null;
  ratingScale: number;
  reviewedAt: string | null;
  providerReply: { content: string | null; moderationState: string | null } | null;
  complaint?: ReviewComplaint;
  reply: ReviewReply | null;
  moderationRequest?: ModerationRequest | null;
}

export interface GoogleReviewLocation {
  locationId: string;
  accountId: string;
  connected: boolean;
}

export interface ReclameAquiCompany {
  companyId: string;
  name: string | null;
  connected: boolean;
}
