import { memo } from 'react'
import ReactMarkdown, { type Components } from 'react-markdown'
import remarkGfm from 'remark-gfm'

// Raw HTML in a reply is never rendered (react-markdown's default). Images are left out too:
// loading one would send whatever its URL holds to another site.
const components: Components = {
  a: ({ node: _node, ...props }) => <a {...props} target="_blank" rel="noreferrer noopener" />,
  table: ({ node: _node, ...props }) => (
    <div className="markdown-table"><table {...props} /></div>
  ),
}
const plugins = [remarkGfm]
const disallowed = ['img']

const Markdown = memo(function Markdown({ text }: { text: string }) {
  return (
    <div className="markdown">
      <ReactMarkdown remarkPlugins={plugins} components={components} disallowedElements={disallowed}>
        {text}
      </ReactMarkdown>
    </div>
  )
})

export default Markdown
