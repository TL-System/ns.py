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
      // Leave links to other websites and to addresses of this website.
      if (/^([a-z]+:|\/)/i.test(link)) return link;

      const [target, anchor] = link.split('#');
      // A link to a section of the same page gets the address of the page too: the
      // router does nothing for a link that is only `#section`.
      const name = target ? path.join(path.dirname(page), target) : page;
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
