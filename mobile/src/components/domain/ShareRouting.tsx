import { router, useRootNavigationState } from 'expo-router';
import { useEffect, useRef } from 'react';

import { addShareListener, getInitialShare, type SharedItem } from '../../../modules/share-intent';
import { api } from '../../lib/api';
import { prettyNumber } from '../../lib/format';
import { shareTarget } from '../../lib/share';
import { useToast } from '../ui/Toast';

/** Something shared to OpenCall from another app's Share menu (a place in Maps, a
 *  contact, a number on a web page) opens "Call for me" with the number and name
 *  filled in. Waits for the navigator, which isn't there on the first frame. */
export function ShareRouting() {
  const toast = useToast();
  const navReady = !!useRootNavigationState()?.key;
  const toastRef = useRef(toast);
  useEffect(() => {
    toastRef.current = toast;
  });

  useEffect(() => {
    if (!navReady) return;
    let seq = 0;
    const open = async (item: SharedItem) => {
      const mine = ++seq;
      // The number is written for the owner's country; without the server, India's.
      const homeCc = await api.profile().then(
        (p) => p.home_country_code || '+91',
        (e: unknown) => {
          console.warn("Couldn't read the profile for the country code; using +91.", e);
          return '+91';
        },
      );
      if (mine !== seq) return;
      const { number, name } = shareTarget(item, homeCc);
      if (!number && !name) {
        toastRef.current.info("There's no phone number in what you shared. Copy the number, then tap Paste in Call for me.");
        return;
      }
      router.push({ pathname: '/tasks', params: { number, name, ref: String(Date.now()) } });
      if (number) toastRef.current.success(`Ready to call ${name || prettyNumber(number)}. Say what it should ask, then start the call.`);
      else toastRef.current.info(`Added ${name}. What you shared had no phone number, so add it before calling.`);
    };
    const first = getInitialShare();
    if (first) void open(first);
    const sub = addShareListener((item) => void open(item));
    return () => sub.remove();
  }, [navReady]);

  return null;
}
