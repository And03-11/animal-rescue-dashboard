import type { BounceReason } from './CampaignBounceMetric';

const addressNotFound = 'The recipient’s email address was not found.';
const mailboxFull = 'The mailbox is full.';
const messageTooLarge = 'The email exceeds the server’s size limit.';
const messageRejected = 'The mail server refused this message.';
const unspecifiedPolicyIssue = 'The server reported a security or policy issue without specifying the rule.';

// Basic replies such as 550 can have several causes. Use the enhanced code or the diagnostic.
const statusExplanations: Record<string, string | undefined> = {
  '5.1.1': addressNotFound,
  '5.1.2': 'The recipient’s domain does not exist or cannot receive email.',
  '5.1.3': 'The recipient’s email address has an invalid format.',
  '5.1.6': 'The old address no longer accepts mail and has no forwarding address.',
  '4.2.2': mailboxFull,
  '5.2.2': mailboxFull,
  '5.2.3': messageTooLarge,
  '5.3.4': messageTooLarge,
  '4.4.1': 'The recipient’s mail server did not respond.',
  '4.4.7': 'The mail server stopped trying after the delivery deadline expired.',
  '5.4.7': 'The mail server stopped trying after the delivery deadline expired.',
  '4.7.1': messageRejected,
  '5.7.1': messageRejected,
  '4.7.26': 'The sender’s email authentication did not pass.',
  '5.7.26': 'The sender’s email authentication did not pass.',
};

const diagnosticExplanations: [pattern: RegExp, explanation: string][] = [
  [/^(?:address not found|user unknown|unknown user|no such (?:user|mailbox)|recipient address rejected: user unknown)\b/i, addressNotFound],
  [/^(?:recipient(?:'s)? )?domain does not exist\b/i, 'The recipient’s email domain does not exist.'],
  [/(?:^|:\s*)block(?:ed)? by override\b/i, 'A mail server rule blocked delivery.'],
  [/\bmailbox (?:is )?full\b/i, mailboxFull],
  [/\b(?:message size exceeds|message (?:is )?too (?:large|big))\b/i, messageTooLarge],
  [/\brate[ -]limit(?:ed| exceeded)\b/i, 'The mail provider limited the rate of sending.'],
];

export function explainBounceReason(reason?: BounceReason): string {
  const diagnostic = reason?.diagnostic?.trim() ?? '';
  const reply = diagnostic.replace(/^[45]\d{2}(?:\s+|-)/, '');
  const enhancedReply = reply.match(/^([45]\.\d{1,3}\.\d{1,3})(?:\s+|$)/);
  const message = reply.slice(enhancedReply?.[0].length ?? 0);
  const explicitReason = diagnosticExplanations.find(([pattern]) => pattern.test(message))?.[1];
  const refused = /^(?:message not allowed|message blocked|message rejected|delivery not authori[sz]ed)\b/i.test(message);
  const status = enhancedReply?.[1] ?? reason?.status_code;

  return explicitReason
    ?? statusExplanations[enhancedReply?.[1] ?? '']
    ?? (refused ? messageRejected : statusExplanations[status ?? ''])
    ?? (status === '4.7.0' || status === '5.7.0' ? unspecifiedPolicyIssue : undefined)
    ?? (status === '5.0.0' ? 'Fallo permanente de entrega, motivo no especificado' : undefined)
    ?? 'The mail server did not specify a clear reason.';
}
