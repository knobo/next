export function escHtml(s: string): string {
	return s
		.replace(/&/g, '&amp;')
		.replace(/</g, '&lt;')
		.replace(/>/g, '&gt;')
		.replace(/"/g, '&quot;')
		.replace(/'/g, '&#39;');
}

export function parseList(val: unknown): string[] {
	if (!val) return [];
	if (Array.isArray(val)) return val.map((x) => String(x)).filter(Boolean);
	if (typeof val === 'string') {
		const trimmed = val.trim();
		if (!trimmed) return [];
		if (trimmed.startsWith('[')) {
			try {
				const parsed = JSON.parse(trimmed);
				if (Array.isArray(parsed)) return parsed.map((x) => String(x)).filter(Boolean);
			} catch {
				// fallback below
			}
		}
		return trimmed
			.split(',')
			.map((x) => x.trim())
			.filter(Boolean);
	}
	return [];
}

export function relTime(iso?: string | null): string {
	if (!iso) return '—';
	const t = Date.parse(iso);
	if (Number.isNaN(t)) return iso.slice(0, 16).replace('T', ' ');
	const diffSec = Math.max(0, Math.floor((Date.now() - t) / 1000));
	if (diffSec < 60) return `${diffSec}s`;
	const min = Math.floor(diffSec / 60);
	if (min < 60) return `${min}m`;
	const hr = Math.floor(min / 60);
	if (hr < 48) return `${hr}t`;
	const days = Math.floor(hr / 24);
	return `${days}d`;
}

export function fmtTokens(n?: number | null): string {
	if (n == null) return '—';
	if (n >= 1_000_000) return `${(n / 1_000_000).toFixed(1)}M`;
	if (n >= 1_000) return `${Math.round(n / 1_000)}k`;
	return String(n);
}

export function safeHref(url?: string | null): string | null {
	if (!url) return null;
	const raw = url.trim();
	if (/^https?:\/\/[^\s"'<>]+$/i.test(raw)) return raw;
	return null;
}

function renderInline(escaped: string): string {
	const parts = escaped.replace(/\u0000/g, '').split(/(`[^`\n]+`)/g);
	return parts
		.map((part) => {
			if (part.startsWith('`') && part.endsWith('`') && part.length >= 2) {
				return `<code class="md-code">${part.slice(1, -1)}</code>`;
			}
			const links: string[] = [];
			let s = part.replace(/\[([^\]\n]{1,200})\]\(([^)\s]{1,500})\)/g, (_, label, url) => {
				const rawUrl = url.replace(/&amp;/g, '&').trim();
				const href = safeHref(rawUrl);
				if (!href) return label;
				const idx = links.length;
				links.push(
					`<a href="${escHtml(href)}" target="_blank" rel="noopener noreferrer">${label}</a>`
				);
				return `\u0000LINK${idx}\u0000`;
			});
			s = s.replace(/\*\*([^*\n]{1,300})\*\*/g, '<strong>$1</strong>');
			s = s.replace(/(?<![*\w])\*([^*\n]{1,300})\*(?!\w)/g, '<em>$1</em>');
			if (links.length) {
				s = s.replace(/\u0000LINK(\d+)\u0000/g, (_, idx) => links[Number(idx)] ?? '');
			}
			return s;
		})
		.join('');
}

export function renderMarkdown(text?: string | null): string {
	if (!text) return '';
	const lines = text.replace(/\r\n/g, '\n').split('\n');
	const out: string[] = [];
	let i = 0;
	let inList: 'ul' | 'ol' | null = null;

	const closeList = () => {
		if (inList) {
			out.push(`</${inList}>`);
			inList = null;
		}
	};

	while (i < lines.length) {
		const line = lines[i];
		const fence = line.match(/^\s*```+\s*([A-Za-z0-9_+-]*)\s*$/);
		if (fence) {
			closeList();
			const lang = fence[1] || 'text';
			const codeLines: string[] = [];
			i++;
			while (i < lines.length && !/^\s*```+\s*$/.test(lines[i])) {
				codeLines.push(lines[i]);
				i++;
			}
			if (i < lines.length) i++;
			const codeEsc = escHtml(codeLines.join('\n'));
			out.push(
				`<div class="code-block"><div class="code-head"><span>${escHtml(lang)}</span><button type="button" class="copy-btn" data-copy-code>Kopier</button></div><pre><code>${codeEsc}</code></pre></div>`
			);
			continue;
		}

		const heading = line.match(/^(#{1,4})\s+(.*)$/);
		if (heading) {
			closeList();
			const lvl = Math.min(4, heading[1].length + 1);
			out.push(`<h${lvl}>${renderInline(escHtml(heading[2]))}</h${lvl}>`);
			i++;
			continue;
		}

		const uli = line.match(/^\s*[-*+]\s+(.*)$/);
		if (uli) {
			if (inList !== 'ul') {
				closeList();
				inList = 'ul';
				out.push('<ul>');
			}
			out.push(`<li>${renderInline(escHtml(uli[1]))}</li>`);
			i++;
			continue;
		}

		const oli = line.match(/^\s*\d{1,3}[.)]\s+(.*)$/);
		if (oli) {
			if (inList !== 'ol') {
				closeList();
				inList = 'ol';
				out.push('<ol>');
			}
			out.push(`<li>${renderInline(escHtml(oli[1]))}</li>`);
			i++;
			continue;
		}

		if (!line.trim()) {
			closeList();
			i++;
			continue;
		}

		closeList();
		const para: string[] = [line];
		i++;
		while (
			i < lines.length &&
			lines[i].trim() &&
			!/^\s*```/.test(lines[i]) &&
			!/^#{1,4}\s/.test(lines[i]) &&
			!/^\s*[-*+]\s/.test(lines[i]) &&
			!/^\s*\d{1,3}[.)]\s/.test(lines[i])
		) {
			para.push(lines[i]);
			i++;
		}
		out.push(`<p>${para.map((l) => renderInline(escHtml(l))).join('<br />')}</p>`);
	}
	closeList();
	return out.join('\n');
}
