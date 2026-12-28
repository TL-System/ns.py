// Links in the pages are relative file paths, so that they also work on GitHub.
// On the website, a link to another page becomes the address of that page, and a
// link to any other file of the repository becomes its address on GitHub.
import path from 'node:path';
import type { Nodes, Root } from 'mdast';
import type { VFile } from 'vfile';

const GITHUB = 'https://github.com/TL-System/ns.py/blob/main';
/** Where the pages are in the repository. */
const PAGES = 'docs/content/docs';

/** `folder` holds the pages in this website, and `base` is the address of the first one. */
export function remarkLinks({ folder, base }: { folder: string; base: string }) {
  return () => (tree: Root, file: VFile) => {
    const page = path.relative(path.resolve(folder), file.path);
    if (page.startsWith('..')) return;

    const address = (link: string) => {
      // Leave links to other websites, to this website, and within the page.
      if (/^([a-z]+:|\/|#)/i.test(link)) return link;

      const [target, anchor] = link.split('#');
      const name = path.join(path.dirname(page), target);
      const url =
        name.startsWith('..') || !name.endsWith('.mdx')
          ? `${GITHUB}/${path.join(PAGES, name)}`
          : path.join(base, name.replace(/(^|\/)index\.mdx$|\.mdx$/, ''));
      return anchor ? `${url}#${anchor}` : url;
    };

    const visit = (node: Nodes) => {
      if (node.type === 'link' || node.type === 'definition') node.url = address(node.url);
      // The href of a <Card>.
      if (node.type === 'mdxJsxFlowElement') {
        for (const attribute of node.attributes) {
          if (
            'name' in attribute &&
            attribute.name === 'href' &&
            typeof attribute.value === 'string'
          )
            attribute.value = address(attribute.value);
        }
      }
      if ('children' in node) node.children.forEach(visit);
    };
    visit(tree);
  };
}
