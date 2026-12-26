'use strict';

/* md.js — minimal Markdown renderer for LLM output.

   Replaces the `marked` CDN dependency. Critically, this escapes HTML
   *before* parsing: the input is model-generated text from Perplexity, so
   passing it through a renderer that permits raw HTML is an injection path.
   Nothing here ever emits a tag it did not construct itself.

   Supports what the research prompts actually produce: ## headings, bold,
   italic, inline code, links, bullet and numbered lists, blockquotes,
   horizontal rules, and paragraphs. */

const ESCAPES = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };

export function escapeHtml(str) {
  return String(str ?? '').replace(/[&<>"']/g, ch => ESCAPES[ch]);
}

/* Both link forms: [label](address), or a bare address after a space or "(".
   The label has no bracket in it, which keeps a long run of "[" quick. */
const ADDRESS = String.raw`https?:\/\/(?:&amp;|&#39;|[^\s)&<>"'\0])+`;
const LINK = new RegExp(String.raw`\[([^\[\]]+)\]\((${ADDRESS})\)|(^|[\s(])(${ADDRESS})`, 'g');

const openLink = (address) =>
  `<a href="${address.replace(/&#39;/g, '%27')}" target="_blank" rel="noopener noreferrer">`;

/* Where a bare address stops: closing marks and sentence punctuation at its end
   belong to the text around it. Counted from the end, so a long run of marks
   stays quick. An "&amp;" is part of the address, ";" and all. */
function addressEnd(bare) {
  let end = bare.length;
  for (;;) {
    if (bare.endsWith('&#39;', end)) end -= 5;
    else if ('*`.,;:!?'.includes(bare[end - 1]) && !bare.endsWith('&amp;', end)) end -= 1;
    else return end;
  }
}

/* Inline formatting. Runs on already-escaped text, so any < > in the source
   is inert by this point and only our own markup survives.

   Links are written first, once, and set aside behind \0n\0 marks, so the
   code and emphasis rules cannot change an address. */
function inline(text) {
  const kept = [];
  const keep = (html) => `\0${kept.push(html) - 1}\0`;
  return text
    .replace(LINK, (whole, label, url, before, bare) => {
      // Only http(s) links — blocks javascript: and data: URLs by construction.
      if (url) return `${keep(openLink(url))}${label}</a>`;
      const end = addressEnd(bare);
      const address = bare.slice(0, end);
      if (/^https?:\/\/$/.test(address)) return whole;     // nothing but the scheme
      return before + keep(`${openLink(address)}${address}</a>`) + bare.slice(end);
    })
    .replace(/`([^`]+)`/g, '<code>$1</code>')
    .replace(/\*\*\*([^*]+)\*\*\*/g, '<strong><em>$1</em></strong>')
    .replace(/\*\*([^*]+)\*\*/g, '<strong>$1</strong>')
    .replace(/(^|[^*])\*([^*\n]+)\*/g, '$1<em>$2</em>')
    .replace(/\0(\d+)\0/g, (_, i) => kept[i]);
}

export function renderMarkdown(src) {
  if (!src) return '';

  // \0 is inline()'s own mark, so none may arrive with the text.
  const lines = escapeHtml(src).replace(/\0/g, '').split('\n');
  const out = [];
  let listType = null;      // 'ul' | 'ol' | null
  let paragraph = [];

  const flushParagraph = () => {
    if (paragraph.length) {
      out.push(`<p>${inline(paragraph.join(' '))}</p>`);
      paragraph = [];
    }
  };
  const closeList = () => {
    if (listType) { out.push(`</${listType}>`); listType = null; }
  };
  const openList = (type) => {
    if (listType !== type) { closeList(); out.push(`<${type}>`); listType = type; }
  };

  for (const raw of lines) {
    const line = raw.trimEnd();

    if (!line.trim()) { flushParagraph(); closeList(); continue; }

    const heading = line.match(/^(#{1,6})\s+(.*)$/);
    if (heading) {
      flushParagraph(); closeList();
      const level = heading[1].length;
      out.push(`<h${level}>${inline(heading[2].trim())}</h${level}>`);
      continue;
    }

    if (/^(-{3,}|\*{3,}|_{3,}|━{3,})$/.test(line.trim())) {
      flushParagraph(); closeList();
      out.push('<hr/>');
      continue;
    }

    const bullet = line.match(/^\s*[-*•]\s+(.*)$/);
    if (bullet) {
      flushParagraph(); openList('ul');
      out.push(`<li>${inline(bullet[1])}</li>`);
      continue;
    }

    const numbered = line.match(/^\s*\d+[.)]\s+(.*)$/);
    if (numbered) {
      flushParagraph(); openList('ol');
      out.push(`<li>${inline(numbered[1])}</li>`);
      continue;
    }

    const quote = line.match(/^\s*&gt;\s?(.*)$/);   // '>' is escaped by now
    if (quote) {
      flushParagraph(); closeList();
      out.push(`<blockquote>${inline(quote[1])}</blockquote>`);
      continue;
    }

    closeList();
    paragraph.push(line.trim());
  }

  flushParagraph();
  closeList();
  return out.join('\n');
}
