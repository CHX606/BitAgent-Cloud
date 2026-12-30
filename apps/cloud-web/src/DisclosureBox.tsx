import { useEffect, useState } from 'react';
import { cloudApi } from './api';
import type { Disclosure } from './types';

/** 这个任务把哪些内容发给了哪个模型。随任务更新重新取。 */
export function DisclosureBox({ taskId, stamp }: { taskId: string; stamp: string }) {
  const [got, setGot] = useState<{ taskId: string; data: Disclosure } | null>(null);
  const [failed, setFailed] = useState(false);
  useEffect(() => {
    let gone = false;
    cloudApi
      .taskDisclosure(taskId)
      .then((data) => !gone && (setGot({ taskId, data }), setFailed(false)))
      .catch(() => !gone && setFailed(true));
    return () => {
      gone = true;
    };
  }, [taskId, stamp]);
  const d = got?.taskId === taskId ? got.data : null;
  if (!d) return failed ? <p className="muted">发给模型的内容没加载出来。</p> : null;
  const files = d.files ?? [];
  return (
    <section className="disclosure" aria-label="发给模型的内容">
      <h3>发给模型的内容</h3>
      {files.length === 0 && !d.outputs ? (
        <p className="muted">还没有把仓库内容发给模型。</p>
      ) : (
        <>
          <p>
            {d.models?.length
              ? d.models.map((m) => `${m.model}（${m.host}）`).join('、')
              : '当时没有记录用的是哪个模型'}
          </p>
          <details>
            <summary>{files.length} 个文件的内容</summary>
            <ul className="mono">
              {files.map((f) => (
                <li key={f.path}>{f.path}</li>
              ))}
            </ul>
          </details>
          {d.outputs > 0 && (
            <p className="muted">
              另有 {d.outputs} 次命令和测试的输出，共 {d.output_chars.toLocaleString('zh-CN')} 字；完整命令在“对话”里能看到。
            </p>
          )}
        </>
      )}
      {(d.outbound ?? []).length > 0 && (
        <div className="warn-text">
          <p>这些命令可能往外发送过内容，请看一眼：</p>
          <ul className="mono">
            {d.outbound.map((o) => (
              <li key={o.at + o.command}>{o.command}</li>
            ))}
          </ul>
        </div>
      )}
      {(d.private_paths ?? []).length > 0 && <p className="muted">不许发给 AI：{d.private_paths.join('、')}</p>}
    </section>
  );
}
