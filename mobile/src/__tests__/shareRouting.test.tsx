// Sharing a place, contact or number to OpenCall from another app's Share menu
// opens Call for me with it filled in.

const mockNavState = { current: undefined as { key: string } | undefined };
jest.mock('expo-router', () => ({
  ...jest.requireActual('expo-router'),
  router: { push: jest.fn(), replace: jest.fn(), back: jest.fn() },
  useRootNavigationState: () => mockNavState.current,
}));

type Item = { text: string; subject: string; type: string };
const mockShare = { initial: null as Item | null, listener: null as ((item: Item) => void) | null };
jest.mock('../../modules/share-intent', () => ({
  getInitialShare: () => {
    const item = mockShare.initial;
    mockShare.initial = null;
    return item;
  },
  addShareListener: (fn: (item: Item) => void) => {
    mockShare.listener = fn;
    return { remove: () => (mockShare.listener = null) };
  },
}));

import { act, render, screen, waitFor } from '@testing-library/react-native';
import { router } from 'expo-router';

import { ShareRouting } from '../components/domain/ShareRouting';
import { ToastProvider } from '../components/ui/Toast';
import { resetApi, useMockServer } from '../test/mockApi';

const ui = () => (
  <ToastProvider>
    <ShareRouting />
  </ToastProvider>
);

beforeEach(async () => {
  jest.clearAllMocks();
  mockNavState.current = { key: 'root' };
  mockShare.initial = null;
  mockShare.listener = null;
  await useMockServer();
});
afterEach(resetApi);

test('the share that opened the app fills Call for me with the number and the name', async () => {
  mockShare.initial = { text: 'Paradise Restaurant: 040 2345 6789', subject: '', type: 'text/plain' };
  await render(ui());
  await waitFor(() =>
    expect(router.push).toHaveBeenCalledWith({
      pathname: '/tasks',
      params: expect.objectContaining({ number: '+914023456789', name: 'Paradise Restaurant' }),
    }),
  );
  expect(await screen.findByText(/Ready to call Paradise Restaurant/)).toBeTruthy();
});

test('waits for the navigator, then handles a share that arrives while the app is open', async () => {
  mockNavState.current = undefined;
  const view = await render(ui());
  expect(mockShare.listener).toBeNull();
  mockNavState.current = { key: 'root' };
  await view.rerender(ui());
  expect(router.push).not.toHaveBeenCalled();
  await act(async () => mockShare.listener?.({ text: 'BEGIN:VCARD\nFN:Kiran Rao\nTEL;CELL:98490 12345\nEND:VCARD', subject: '', type: 'text/x-vcard' }));
  await waitFor(() =>
    expect(router.push).toHaveBeenCalledWith({
      pathname: '/tasks',
      params: expect.objectContaining({ number: '+919849012345', name: 'Kiran Rao' }),
    }),
  );
});

test('a Maps place with no number still opens the form, and says to add the number', async () => {
  mockShare.initial = { text: 'Hotel Minerva Grand\nhttps://maps.app.goo.gl/AbC123', subject: '', type: 'text/plain' };
  await render(ui());
  await waitFor(() =>
    expect(router.push).toHaveBeenCalledWith({ pathname: '/tasks', params: expect.objectContaining({ number: '', name: 'Hotel Minerva Grand' }) }),
  );
  expect(await screen.findByText(/had no phone number/)).toBeTruthy();
});

test('a share with neither opens nothing and says why', async () => {
  mockShare.initial = { text: 'https://maps.app.goo.gl/AbC123', subject: '', type: 'text/plain' };
  await render(ui());
  expect(await screen.findByText(/no phone number in what you shared/)).toBeTruthy();
  expect(router.push).not.toHaveBeenCalled();
});
