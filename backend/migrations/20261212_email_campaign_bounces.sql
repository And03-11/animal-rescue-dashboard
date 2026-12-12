BEGIN;

CREATE TABLE IF NOT EXISTS public.email_campaign_bounces (
    delivery_id UUID PRIMARY KEY REFERENCES public.email_campaign_deliveries(id) ON DELETE CASCADE,
    campaign_id TEXT NOT NULL,
    recipient_email_normalized TEXT NOT NULL,
    sender_account TEXT,
    sent_at TIMESTAMPTZ NOT NULL,
    bounce_type TEXT NOT NULL CHECK (bounce_type IN ('hard', 'soft', 'policy', 'unknown')),
    status_code TEXT,
    diagnostic TEXT,
    forwarded BOOLEAN NOT NULL DEFAULT FALSE,
    suggested_email TEXT,
    checked_at TIMESTAMPTZ NOT NULL
);

ALTER TABLE public.email_campaign_bounces ENABLE ROW LEVEL SECURITY;

CREATE INDEX IF NOT EXISTS idx_email_campaign_bounces_recipient
    ON public.email_campaign_bounces (recipient_email_normalized, sent_at DESC);

COMMIT;
