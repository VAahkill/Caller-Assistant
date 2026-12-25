import { requireOptionalNativeModule } from 'expo';

/** What another app shared with OpenCall from its Share menu. */
export interface SharedItem {
  /** The shared text, or a contact card's vCard text. */
  text: string;
  /** Some apps put a title here (a place's name, a page's title). */
  subject: string;
  /** Its MIME type, such as text/plain or text/x-vcard. */
  type: string;
}

interface ShareIntentModule {
  getInitialShare(): SharedItem | null;
  addListener(event: 'onShare', listener: (item: SharedItem) => void): { remove(): void };
}

// Android only; elsewhere (iOS, the web preview, tests) nothing is ever shared in.
const native = requireOptionalNativeModule<ShareIntentModule>('OpenCallShareIntent');

/** The share that opened the app, handed over once. */
export function getInitialShare(): SharedItem | null {
  return native?.getInitialShare() ?? null;
}

/** Shares that arrive while the app is open. */
export function addShareListener(listener: (item: SharedItem) => void): { remove(): void } {
  return native?.addListener('onShare', listener) ?? { remove() {} };
}
