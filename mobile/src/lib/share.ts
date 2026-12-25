import { phoneFromText } from './format';
import { normalizeNumber } from './phone';

/** What another app shared (see modules/share-intent). */
export interface Shared {
  text: string;
  subject?: string;
  type?: string;
}

/** Who to call, from what was shared: a number and a name when there are any. */
export interface ShareTarget {
  number: string;
  name: string;
}

const URL_RE = /\b(?:https?:\/\/|www\.)\S+/gi;
const MAX_NAME = 60;

/** vCard 3/4 lines, unfolded (a line starting with a space or tab continues the one before). */
function vcardLines(text: string): string[] {
  return text.replace(/\r\n?/g, '\n').replace(/\n[ \t]/g, '').split('\n');
}

function vcardValue(line: string): string {
  const i = line.indexOf(':');
  return i < 0 ? '' : line.slice(i + 1).replace(/\\([,;\\])/g, '$1').replace(/\\n/gi, ' ').trim();
}

function fromVcard(text: string): ShareTarget {
  let name = '';
  let structured = '';
  const phones: { value: string; cell: boolean; preferred: boolean }[] = [];
  for (const line of vcardLines(text)) {
    // Apple and Android put "item1." in front of some properties.
    const key = line.split(':', 1)[0].replace(/^item\d+\./i, '').toUpperCase();
    if (key === 'FN' || key.startsWith('FN;')) name = name || vcardValue(line);
    else if (key === 'N' || key.startsWith('N;')) {
      const [family = '', given = ''] = vcardValue(line).split(';');
      structured = `${given} ${family}`.trim();
    } else if (key === 'TEL' || key.startsWith('TEL;')) {
      const value = vcardValue(line).replace(/^tel:/i, '');
      if (value.replace(/\D/g, '').length >= 6) phones.push({ value, cell: /CELL|MOBILE/.test(key), preferred: /PREF/.test(key) });
    }
  }
  const phone = phones.find((p) => p.preferred) ?? phones.find((p) => p.cell) ?? phones[0];
  return { number: phone?.value ?? '', name: (name || structured).slice(0, MAX_NAME) };
}

/** The first line that reads like a name: not a link, not the number, not empty. */
function nameFrom(lines: string[], number: string): string {
  const digits = number.replace(/\D/g, '');
  for (const raw of lines) {
    // Google Maps writes "Paradise Biryani · 4.1 (star) · Biryani restaurant": keep the name.
    const line = raw.replace(URL_RE, '').split(/\s+[·|\u2022]\s+/)[0].trim().replace(/[\s:,-]+$/, '');
    if (!line || !/\p{L}/u.test(line)) continue;
    if (digits && line.replace(/\D/g, '').includes(digits)) {
      // "Paradise Restaurant: 040 2345 6789" names the place; "Call 040... to book" doesn't.
      const before = /^(.*?)[\s:,-]*\+?\d[\d\s().-]{7,}\d$/.exec(line)?.[1]?.trim() ?? '';
      if (/\p{L}{2}/u.test(before) && before.length <= MAX_NAME && !/^(call|phone|tel|mobile|ph|contact)\b/i.test(before)) return before;
      continue;
    }
    if (line.length <= MAX_NAME) return line;
  }
  return '';
}

/** "Paradise Biryani\nhttps://maps.app.goo.gl/..." -> name only; a contact card ->
 *  its name and number; "Call 040 2345 6789 to book" -> the number. The number is
 *  normalised for the home country; links are left out first, so map
 *  coordinates in them aren't read as a number. */
export function shareTarget(shared: Shared, homeCc = '+91'): ShareTarget {
  const text = shared.text ?? '';
  const isCard = /vcard/i.test(shared.type ?? '') || /^\s*BEGIN:VCARD/i.test(text);
  if (isCard) {
    const card = fromVcard(text);
    return { number: card.number ? normalizeNumber(card.number, homeCc) : '', name: card.name };
  }
  const withoutLinks = text.replace(URL_RE, ' ');
  const found = phoneFromText(withoutLinks) || phoneFromText(shared.subject ?? '');
  const number = found ? normalizeNumber(found, homeCc) : '';
  const subject = (shared.subject ?? '').trim();
  const name = nameFrom([subject, ...text.split(/\r?\n/)], found);
  return { number, name };
}
