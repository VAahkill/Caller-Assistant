import { shareTarget } from '../share';

describe('shareTarget', () => {
  it('takes the name from a Google Maps place, and no number from its link', () => {
    const shared = {
      text: 'Paradise Biryani · 4.1★(12,345) · Biryani restaurant\nhttps://www.google.com/maps/place/Paradise/@17.4239176,78.4482103,17z',
      type: 'text/plain',
    };
    expect(shareTarget(shared)).toEqual({ number: '', name: 'Paradise Biryani' });
  });

  it('reads a short Maps link with the name on the line before', () => {
    expect(shareTarget({ text: 'Hotel Minerva Grand\nhttps://maps.app.goo.gl/AbC123xyz' })).toEqual({ number: '', name: 'Hotel Minerva Grand' });
  });

  it('finds a number in plain text and normalises it', () => {
    expect(shareTarget({ text: 'Paradise Restaurant: 040 2345 6789' })).toEqual({ number: '+914023456789', name: 'Paradise Restaurant' });
    expect(shareTarget({ text: '+91 98480-12345' })).toEqual({ number: '+919848012345', name: '' });
  });

  it("doesn't call a sentence around the number a name", () => {
    expect(shareTarget({ text: 'Call 040 2345 6789 to book a table' })).toEqual({ number: '+914023456789', name: '' });
    expect(shareTarget({ text: 'Spice Garden\nPhone: 98480 12345' })).toEqual({ number: '+919848012345', name: 'Spice Garden' });
  });

  it('uses the subject an app sends as the name', () => {
    expect(shareTarget({ text: 'https://example.com/menu  Order on 9876543210', subject: 'Spice Garden - Menu' })).toEqual({
      number: '+919876543210',
      name: 'Spice Garden - Menu',
    });
  });

  it('reads a shared contact card', () => {
    const card = [
      'BEGIN:VCARD',
      'VERSION:2.1',
      'N:Rao;Kiran;;;',
      'FN:Kiran Rao',
      'TEL;HOME:040-23456789',
      'TEL;CELL;PREF:+91 98490 12345',
      'END:VCARD',
    ].join('\r\n');
    expect(shareTarget({ text: card, type: 'text/x-vcard' })).toEqual({ number: '+919849012345', name: 'Kiran Rao' });
  });

  it('unfolds long card lines and falls back to the structured name', () => {
    const card = 'BEGIN:VCARD\nVERSION:3.0\nN:Grand;Hotel Minerva;;;\nitem1.TEL;type=WORK:tel:040 66\n 112233\nEND:VCARD';
    expect(shareTarget({ text: card, type: 'text/vcard' })).toEqual({ number: '+914066112233', name: 'Hotel Minerva Grand' });
  });

  it('gives nothing for text with neither a name nor a number', () => {
    expect(shareTarget({ text: 'https://maps.app.goo.gl/AbC123xyz' })).toEqual({ number: '', name: '' });
  });
});
