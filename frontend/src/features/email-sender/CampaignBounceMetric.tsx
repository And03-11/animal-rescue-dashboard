import { useEffect, useState } from 'react';
import { Button, Stack, Typography } from '@mui/material';
import apiClient from '../../api/axiosConfig';

export type BounceType = 'hard' | 'soft' | 'policy' | 'unknown';

export interface BounceReason {
  status_code: string | null;
  diagnostic: string | null;
  bounce_type?: BounceType;
  suggested_email?: string | null;
}

export interface BounceSnapshot {
  confirmed: number | null;
  covered: number;
  accepted: number;
  unavailable_accounts: number;
  checked_at: string;
  bounced_delivery_ids?: string[];
  bounce_reasons_by_delivery_id?: Record<string, BounceReason>;
  history_saved?: boolean;
}

interface BounceReport {
  running: boolean;
  failed: boolean;
  snapshot: BounceSnapshot | null;
}

const checkedTime = new Intl.DateTimeFormat('en-US', {
  timeZone: 'America/Costa_Rica',
  dateStyle: 'short',
  timeStyle: 'short',
});

export function CampaignBounceMetric({ campaignId, sent, onSnapshotChange }: {
  campaignId: string;
  sent: number;
  onSnapshotChange: (snapshot: BounceSnapshot | null) => void;
}) {
  const endpoint = `/sender/campaigns/${encodeURIComponent(campaignId)}/bounce-report`;
  const [report, setReport] = useState<BounceReport | null>(null);
  const [error, setError] = useState(false);
  const [requesting, setRequesting] = useState(false);
  const [refresh, setRefresh] = useState(0);
  const hasSends = sent > 0;

  useEffect(() => {
    if (!hasSends) return;
    const controller = new AbortController();
    let nextPoll: number | undefined;
    async function load() {
      try {
        const response = await apiClient.get<BounceReport>(endpoint, { signal: controller.signal });
        if (controller.signal.aborted) return;
        setReport(response.data);
        onSnapshotChange(response.data.snapshot);
        setError(false);
        if (response.data.running) nextPoll = window.setTimeout(load, 5000);
      } catch {
        if (!controller.signal.aborted) {
          setError(true);
          setReport((previous) => previous ? { ...previous, running: false } : null);
        }
      }
    }
    void load();
    return () => {
      controller.abort();
      window.clearTimeout(nextPoll);
    };
  }, [endpoint, refresh, hasSends, onSnapshotChange]);

  async function start() {
    setRequesting(true);
    try {
      const response = await apiClient.post<BounceReport>(endpoint);
      setReport(response.data);
      setError(false);
      setRefresh((value) => value + 1);
    } catch {
      setError(true);
    } finally {
      setRequesting(false);
    }
  }

  const snapshot = report?.snapshot;
  const running = requesting || report?.running;
  const accepted = Math.max(sent, snapshot?.accepted ?? 0);
  return (
    <Stack spacing={0.5} alignItems="flex-start">
      <Typography variant="body2" color="text.secondary">Confirmed bounces</Typography>
      <Typography variant="h4" className="dashboard-data-value" sx={{ fontWeight: 750 }}>
        {snapshot?.confirmed?.toLocaleString() ?? '—'}
      </Typography>
      {snapshot && (
        <Typography
          variant="caption"
          color={snapshot.covered < accepted ? 'warning.main' : 'text.secondary'}
        >
          {snapshot.covered.toLocaleString()} of {accepted.toLocaleString()} sends checked
          {' · '}{checkedTime.format(new Date(snapshot.checked_at))} CR
        </Typography>
      )}
      {snapshot && snapshot.unavailable_accounts > 0 && (
        <Typography variant="caption" color="text.secondary">
          {snapshot.unavailable_accounts} sender {snapshot.unavailable_accounts === 1 ? 'account' : 'accounts'} could not be fully checked.
        </Typography>
      )}
      {(error || report?.failed) && (
        <Typography variant="caption" color="error.main">Bounce check unavailable. Try again.</Typography>
      )}
      {snapshot?.history_saved === false && (
        <Typography variant="caption" color="warning.main">Bounce history could not be saved. Refresh to try again.</Typography>
      )}
      {hasSends && (
        <Button size="small" variant="text" sx={{ ml: -1 }} disabled={running} onClick={() => void start()}>
          {running ? 'Checking Gmail…' : snapshot ? 'Refresh bounces' : 'Check Gmail'}
        </Button>
      )}
    </Stack>
  );
}
