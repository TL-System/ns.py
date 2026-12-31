import { defineConfig, defineDocs } from 'fumadocs-mdx/config';
import { remarkLinks } from './links';

export const docs = defineDocs({
  dir: 'content/docs',
});

export default defineConfig({
  mdxOptions: {
    remarkPlugins: [remarkLinks({ folder: 'content/docs', base: '/docs' })],
  },
});
