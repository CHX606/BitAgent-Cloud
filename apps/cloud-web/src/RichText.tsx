import type { CSSProperties, ReactNode } from 'react';
import './richtext.css';

/** 行内只认 **加粗** 和 `代码`，其余原样显示 */
export function inline(text: string): ReactNode[] {
  return text.split(/(\*\*[^*]+\*\*|`[^`]+`)/).map((part, i) => {
    if (part.length > 4 && part.startsWith('**') && part.endsWith('**')) return <strong key={i}>{part.slice(2, -2)}</strong>;
    if (part.length > 2 && part.startsWith('`') && part.endsWith('`')) return <code key={i}>{part.slice(1, -1)}</code>;
    return part;
  });
}

/** 模型写的 Markdown 按纯文本逐行显示：标题加粗、列表缩进、代码块用等宽字体 */
export function RichText({ text }: { text: string }) {
  let inCode = false;
  return (
    <div className="rich-text">
      {text.split('\n').map((line, i) => {
        if (/^\s*```/.test(line)) {
          inCode = !inCode;
          return null;
        }
        if (inCode) return <pre key={i}>{line || ' '}</pre>;
        const heading = /^\s*#{1,6}\s+(.*)$/.exec(line);
        if (heading) return <h4 key={i}>{inline(heading[1])}</h4>;
        const item = /^(\s*)([-*+]|\d+[.)、])\s+(.*)$/.exec(line);
        if (item) {
          const depth = Math.min(3, Math.floor(item[1].replace(/\t/g, '  ').length / 2));
          return (
            <p key={i} className="rich-item" style={{ '--depth': depth } as CSSProperties}>
              <span aria-hidden="true">{/\d/.test(item[2]) ? item[2] : '•'}</span>
              <span>{inline(item[3])}</span>
            </p>
          );
        }
        return line.trim() ? <p key={i}>{inline(line)}</p> : <div key={i} className="rich-gap" />;
      })}
    </div>
  );
}
