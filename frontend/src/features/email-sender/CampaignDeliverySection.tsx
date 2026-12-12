import { useMemo, useState } from 'react';
import {
  Alert,
  Box,
  Button,
  Chip,
  MenuItem,
  Paper,
  Stack,
  Table,
  TableBody,
  TableCell,
  TableContainer,
  TableHead,
  TablePagination,
  TableRow,
  TextField,
  Typography,
} from '@mui/material';
import Grid from '@mui/material/Grid';
import { CampaignBounceMetric, type BounceReason, type BounceSnapshot, type BounceType } from './CampaignBounceMetric';
import { explainBounceReason } from './bounceReason';
import type { CampaignDeliveryOutcome, CampaignDeliveryReport } from './types';

type ContactOutcome = CampaignDeliveryOutcome | 'bounced';

const outcomeLabels: Record<ContactOutcome, string> = {
  sent: 'Sent',
  bounced: 'Bounced',
  failed: 'Failed',
  suppressed: 'Skipped',
  pending: 'Pending',
  unconfirmed: 'No recorded outcome',
};

const bounceLabels: Record<BounceType, string> = {
  hard: 'Hard Bounce',
  soft: 'Soft Bounce',
  policy: 'Policy Block',
  unknown: 'Unknown Bounce',
};

const costaRicaTime = new Intl.DateTimeFormat('en-US', {
  timeZone: 'America/Costa_Rica',
  dateStyle: 'short',
  timeStyle: 'medium',
});

function formatTime(value: string | null): string {
  return value ? costaRicaTime.format(new Date(value)) : '—';
}

function BounceReasonDetails({ reason }: { reason: BounceReason }) {
  const status = reason.status_code ? `DSN ${reason.status_code}` : null;
  const details = [status, reason.diagnostic].filter(Boolean).join(' · ');
  return (
    <Stack spacing={0.25} sx={{ mt: 0.5, maxWidth: '38ch', overflowWrap: 'anywhere' }}>
      <Typography variant="body2">{explainBounceReason(reason)}</Typography>
      {details && <Typography variant="caption" color="text.secondary">{details}</Typography>}
      {reason.suggested_email && (
        <Typography variant="body2" color="warning.main" sx={{ mt: 0.5 }}>
          <strong>Possible Email Typo</strong><br />
          Suggested email: {reason.suggested_email}
        </Typography>
      )}
    </Stack>
  );
}

export function CampaignDeliverySection({ campaignId, delivery }: {
  campaignId: string;
  delivery: CampaignDeliveryReport;
}) {
  const [emailSearch, setEmailSearch] = useState('');
  const [outcome, setOutcome] = useState<ContactOutcome | 'all'>('all');
  const [bounceFilter, setBounceFilter] = useState<BounceType | 'all' | 'typo'>('all');
  const [bounceSnapshot, setBounceSnapshot] = useState<BounceSnapshot | null>(null);
  const [page, setPage] = useState(0);
  const [rowsPerPage, setRowsPerPage] = useState(10);
  const bouncedDeliveryIds = bounceSnapshot?.bounced_delivery_ids ?? null;
  const bounceReasons = bounceSnapshot?.bounce_reasons_by_delivery_id;

  const contactRows = useMemo(() => {
    const confirmedBounces = new Set(bouncedDeliveryIds);
    return delivery.contacts.map((contact) => {
      const deliveryId = contact.delivery_id;
      if (contact.outcome !== 'sent' || !deliveryId || !confirmedBounces.has(deliveryId)) {
        return { ...contact, reason: undefined };
      }
      return { ...contact, outcome: 'bounced' as const, reason: bounceReasons?.[deliveryId] };
    });
  }, [delivery.contacts, bouncedDeliveryIds, bounceReasons]);
  const suggestionCount = contactRows.filter((contact) => contact.reason?.suggested_email).length;
  const hasClassifications = contactRows.some((contact) => contact.reason?.bounce_type);
  const search = emailSearch.trim().toLowerCase();
  const contacts = contactRows.filter((contact) => {
    if (outcome !== 'all' && contact.outcome !== outcome) return false;
    if (outcome === 'bounced' && bounceFilter !== 'all') {
      const matchesBounce = bounceFilter === 'typo'
        ? Boolean(contact.reason?.suggested_email)
        : contact.reason?.bounce_type === bounceFilter;
      if (!matchesBounce) return false;
    }
    return contact.email.toLowerCase().includes(search);
  });
  const emptyMessage = outcome === 'bounced' && bouncedDeliveryIds === null && delivery.sent > 0
    ? 'Check Gmail or refresh bounces to list bounced contacts.'
    : 'No matching contacts.';

  const visiblePage = Math.min(page, Math.max(0, Math.ceil(contacts.length / rowsPerPage) - 1));
  const firstRow = visiblePage * rowsPerPage;
  const metrics = [
    { label: 'Audience', value: delivery.audience },
    { label: 'Accepted by Gmail', value: delivery.sent },
    { label: 'Recorded failures', value: delivery.failed },
    { label: 'Skipped by suppression', value: delivery.suppressed },
  ];
  const times = [
    { label: 'Scheduled', value: delivery.scheduled_at },
    { label: 'First accepted', value: delivery.first_sent_at },
    { label: 'Last accepted', value: delivery.last_sent_at },
    { label: 'Finished', value: delivery.completed_at },
  ];
  const senders = delivery.unattributed > 0
    ? [...delivery.senders, { sender: 'Sender not recorded', sent: delivery.unattributed }]
    : delivery.senders;

  return (
    <Stack component="section" spacing={2} sx={{ mb: 3 }} aria-labelledby="delivery-heading">
      <Typography id="delivery-heading" variant="h5" component="h2">Delivery</Typography>
      {!delivery.ledger_available && (
        <Alert severity="warning">The delivery ledger is temporarily unavailable. Showing the saved campaign and send logs.</Alert>
      )}
      <Paper variant="outlined" sx={{ p: { xs: 2, md: 2.5 } }}>
        <Grid container spacing={2}>
          {metrics.map(({ label, value }) => (
            <Grid key={label} size={{ xs: 6, md: 'grow' }}>
              <Typography variant="body2" color="text.secondary">{label}</Typography>
              <Typography variant="h4" className="dashboard-data-value" sx={{ mt: 0.5, fontWeight: 750 }}>
                {value?.toLocaleString() ?? '—'}
              </Typography>
            </Grid>
          ))}
          <Grid size={{ xs: 12, md: 'grow' }}>
            <CampaignBounceMetric
              campaignId={campaignId}
              sent={delivery.sent}
              onSnapshotChange={setBounceSnapshot}
            />
          </Grid>
        </Grid>
        <Box sx={{ borderTop: 1, borderColor: 'divider', mt: 2, pt: 1.75 }}>
          <Typography variant="caption" color="text.secondary">Costa Rica time</Typography>
          <Grid container spacing={1.5} sx={{ mt: 0.75 }}>
            {times.map(({ label, value }) => (
              <Grid key={label} size={{ xs: 6, md: 3 }}>
                <Typography variant="body2" color="text.secondary">{label}</Typography>
                <Typography variant="body2" className="dashboard-data-value">{formatTime(value)}</Typography>
              </Grid>
            ))}
          </Grid>
        </Box>
      </Paper>

      <Grid container spacing={2}>
        <Grid size={{ xs: 12, lg: 4 }}>
          <Paper variant="outlined" sx={{ overflow: 'hidden' }}>
            <Typography variant="h6" component="h3" sx={{ px: 2, py: 1.5 }}>Sends by account</Typography>
            <TableContainer sx={{ maxHeight: 440 }}>
              <Table size="small" stickyHeader aria-label="Sends by account">
                <TableHead>
                  <TableRow><TableCell>Sender</TableCell><TableCell align="right">Sent</TableCell></TableRow>
                </TableHead>
                <TableBody>
                  {senders.length === 0 && (
                    <TableRow><TableCell colSpan={2}>No sends recorded.</TableCell></TableRow>
                  )}
                  {senders.map(({ sender, sent }) => (
                    <TableRow hover key={sender}>
                      <TableCell sx={{ overflowWrap: 'anywhere' }}>{sender}</TableCell>
                      <TableCell align="right" className="dashboard-data-value">{sent.toLocaleString()}</TableCell>
                    </TableRow>
                  ))}
                </TableBody>
              </Table>
            </TableContainer>
          </Paper>
        </Grid>

        <Grid size={{ xs: 12, lg: 8 }}>
          <Paper variant="outlined" sx={{ overflow: 'hidden' }}>
            <Stack spacing={1.25} sx={{ px: 2, py: 1.5 }}>
              <Typography variant="h6" component="h3">Contacts</Typography>
              <Stack direction={{ xs: 'column', sm: 'row' }} spacing={1.25}>
                <TextField
                  fullWidth
                  size="small"
                  label="Search by email"
                  value={emailSearch}
                  onChange={(event) => {
                    setEmailSearch(event.target.value);
                    setPage(0);
                  }}
                />
                <TextField
                  select
                  size="small"
                  label="Outcome"
                  value={outcome}
                  sx={{ minWidth: { sm: 190 } }}
                  onChange={(event) => {
                    setOutcome(event.target.value as ContactOutcome | 'all');
                    setBounceFilter('all');
                    setPage(0);
                  }}
                >
                  <MenuItem value="all">All outcomes</MenuItem>
                  {Object.entries(outcomeLabels).map(([key, label]) => (
                    <MenuItem key={key} value={key}>{label}</MenuItem>
                  ))}
                </TextField>
              </Stack>
              {suggestionCount > 0 && (
                <Alert severity="warning" action={
                  <Button color="inherit" size="small" onClick={() => {
                    setOutcome('bounced');
                    setBounceFilter('typo');
                    setEmailSearch('');
                    setPage(0);
                  }}>Review suggestions</Button>
                }>
                  {suggestionCount} possible email {suggestionCount === 1 ? 'typo' : 'typos'} found.
                </Alert>
              )}
              {outcome === 'bounced' && hasClassifications && (
                <TextField
                  select
                  size="small"
                  label="Bounce Type"
                  value={bounceFilter}
                  sx={{ alignSelf: 'flex-start', minWidth: 190 }}
                  onChange={(event) => {
                    setBounceFilter(event.target.value as BounceType | 'all' | 'typo');
                    setPage(0);
                  }}
                >
                  <MenuItem value="all">All bounce types</MenuItem>
                  {Object.entries(bounceLabels).map(([key, label]) => <MenuItem key={key} value={key}>{label}</MenuItem>)}
                  <MenuItem value="typo">Possible Email Typo</MenuItem>
                </TextField>
              )}
              {outcome === 'bounced' && bouncedDeliveryIds?.length && !bounceReasons ? (
                <Typography variant="caption" color="text.secondary">
                  Refresh bounces to load the reasons for this report.
                </Typography>
              ) : null}
              {outcome === 'bounced' && Boolean(bouncedDeliveryIds?.length && bounceReasons && !hasClassifications) && (
                <Typography variant="caption" color="text.secondary">
                  Refresh bounces to load bounce types and check for possible email typos.
                </Typography>
              )}
            </Stack>
            <TableContainer sx={{ maxHeight: 420 }}>
              <Table size="small" stickyHeader aria-label="Campaign contacts">
                <TableHead>
                  <TableRow>
                    <TableCell>Email</TableCell>
                    <TableCell>Outcome</TableCell>
                    <TableCell>Sender</TableCell>
                    <TableCell>Accepted at</TableCell>
                  </TableRow>
                </TableHead>
                <TableBody>
                  {contacts.length === 0 && (
                    <TableRow><TableCell colSpan={4}>{emptyMessage}</TableCell></TableRow>
                  )}
                  {contacts.slice(firstRow, firstRow + rowsPerPage).map((contact) => (
                    <TableRow key={contact.email} hover>
                      <TableCell>{contact.email}</TableCell>
                      <TableCell>
                        <Chip
                          size="small"
                          label={contact.reason?.bounce_type ? bounceLabels[contact.reason.bounce_type] : outcomeLabels[contact.outcome]}
                          color={contact.outcome === 'sent' ? 'success'
                            : contact.outcome === 'bounced' || contact.outcome === 'failed' ? 'error' : 'default'}
                          variant="outlined"
                        />
                        {contact.outcome === 'bounced' && contact.reason && (
                          <BounceReasonDetails reason={contact.reason} />
                        )}
                      </TableCell>
                      <TableCell>{contact.sender ?? '—'}</TableCell>
                      <TableCell sx={{ whiteSpace: 'nowrap' }}>{formatTime(contact.sent_at)}</TableCell>
                    </TableRow>
                  ))}
                </TableBody>
              </Table>
            </TableContainer>
            <TablePagination
              component="div"
              count={contacts.length}
              page={visiblePage}
              rowsPerPage={rowsPerPage}
              rowsPerPageOptions={[10, 25, 50]}
              onPageChange={(_event, nextPage) => setPage(nextPage)}
              onRowsPerPageChange={(event) => {
                setRowsPerPage(Number(event.target.value));
                setPage(0);
              }}
            />
            {delivery.suppressed !== null && delivery.contacts.filter((contact) => contact.outcome === 'suppressed').length < delivery.suppressed && (
              <Typography variant="caption" color="text.secondary" sx={{ display: 'block', px: 2, pb: 1.5 }}>
                Some skipped contacts are recorded only in the campaign total.
              </Typography>
            )}
          </Paper>
        </Grid>
      </Grid>
    </Stack>
  );
}
