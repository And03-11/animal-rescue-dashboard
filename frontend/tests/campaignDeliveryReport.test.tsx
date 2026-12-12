import React, { act } from 'react';
import { createRoot } from 'react-dom/client';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import { expect, it, vi } from 'vitest';
import apiClient from '../src/api/axiosConfig';
import { CampaignDetailPage } from '../src/pages/CampaignDetailPage';
import type { CampaignDetailsResponse } from '../src/features/email-sender/types';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

it('shows delivery without click tracking and searches the saved recipients', async () => {
  const finished = '2026-12-11T18:12:32Z';
  const data: CampaignDetailsResponse = {
    details: { status: 'Completed', click_tracking_enabled: false, campaign_name: 'Test report' },
    delivery: {
      audience: 2,
      sent: 2,
      failed: 0,
      suppressed: 0,
      scheduled_at: null,
      first_sent_at: finished,
      last_sent_at: finished,
      completed_at: finished,
      ledger_available: true,
      unattributed: 1,
      senders: [{ sender: 'sender@example.org', sent: 1 }],
      contacts: [
        { email: 'person@example.org', outcome: 'sent', sender: 'sender@example.org', sent_at: finished },
        { email: 'legacy@example.org', outcome: 'sent', sender: null, sent_at: null },
      ],
    },
  };
  const get = vi.spyOn(apiClient, 'get').mockImplementation(async (url) => ({
    data: url.endsWith('/bounce-report') ? {
      running: false,
      failed: false,
      snapshot: {
        confirmed: 1,
        covered: 1,
        accepted: 2,
        unavailable_accounts: 1,
        checked_at: finished,
      },
    } : data,
  }));
  const container = document.createElement('div');
  document.body.appendChild(container);
  const root = createRoot(container);

  try {
    await act(async () => root.render(
      <MemoryRouter initialEntries={['/campaign/Campaign_report']}>
        <Routes><Route path="/campaign/:campaignId" element={<CampaignDetailPage />} /></Routes>
      </MemoryRouter>,
    ));

    expect(get).toHaveBeenCalledTimes(2);
    expect(get).toHaveBeenCalledWith('/sender/campaigns/Campaign_report/details', expect.objectContaining({
      params: { include_delivery: true },
    }));
    expect(container.textContent).toContain('Sender not recorded');
    expect(container.textContent).toContain('Confirmed bounces');
    expect(container.textContent).toContain('1 of 2 sends checked');
    expect(container.textContent).toContain('12:12:32 PM');
    expect(container.textContent).toContain('person@example.org');
    expect(container.textContent).toContain('legacy@example.org');

    const search = container.querySelector<HTMLInputElement>('input[type="text"]')!;
    const setValue = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!;
    act(() => {
      setValue.call(search, 'LEGACY');
      search.dispatchEvent(new Event('input', { bubbles: true }));
    });

    expect(container.textContent).not.toContain('person@example.org');
    expect(container.textContent).toContain('legacy@example.org');
  } finally {
    act(() => root.unmount());
    container.remove();
    get.mockRestore();
  }
});
