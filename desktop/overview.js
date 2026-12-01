'use strict';

(function exposeOverview(root) {
  const newest = (a, b) => (b.at || '').localeCompare(a.at || '') || b.id - a.id;

  function summarize(prospects, events, now = new Date()) {
    const cutoff = new Date(now);
    cutoff.setDate(cutoff.getDate() - 30);
    const localDate = [
      cutoff.getFullYear(),
      String(cutoff.getMonth() + 1).padStart(2, '0'),
      String(cutoff.getDate()).padStart(2, '0'),
    ].join('-');
    const sent = [];
    const replies = [];
    const firstMessages = new Set();
    const receivedReplies = new Set();
    const firstMessageByProspect = new Map();

    for (const event of events) {
      if (event.event === 'message_sent' || event.event === 'follow_up_sent') {
        sent.push({ ...event, id: event.id });
        if (event.event === 'message_sent' && event.prospect_id) {
          firstMessageByProspect.set(event.prospect_id, true);
          firstMessages.add(`${event.prospect_id}:${event.at}`);
        }
      }
      if (event.event === 'replied') {
        replies.push(event);
        if (event.prospect_id) receivedReplies.add(event.prospect_id);
      }
    }
    const recent = [];
    const pending = [];
    for (const person of prospects) {
      if (person.connected_at && person.connected_at.slice(0, 10) >= localDate) {
        recent.push({ ...person, at: person.connected_at });
      }
      if ((person.connection_sent_at || person.status === 'connection_sent') && !person.connected_at
        && !person.messaged_at && !['connected', 'messaged', 'replied'].includes(person.status)) {
        pending.push({ ...person, at: person.connection_sent_at });
      }
      if ((person.messaged_at && !firstMessages.has(`${person.id}:${person.messaged_at}`))
        || (['messaged', 'replied'].includes(person.status) && !person.messaged_at && !firstMessageByProspect.has(person.id))) {
        sent.push({ ...person, at: person.messaged_at, event: 'first_message' });
      }
      if (person.status === 'replied' && !receivedReplies.has(person.id)) {
        replies.push({ ...person, at: null, event: 'legacy_reply' });
      }
    }
    return {
      recent: recent.sort(newest), pending: pending.sort(newest), sent: sent.sort(newest), replies: replies.sort(newest),
    };
  }
  if (typeof module !== 'undefined') module.exports = { summarize };
  else root.summarizeOutreach = summarize;
})(globalThis);
