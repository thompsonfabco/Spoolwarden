-- kind: expand
-- Only root's role writes the Anthropic key, the label reader's token and the GitHub token (S08, S09, S26), as in file
-- mode: the Hub's service role reads them. The policies come from manifest.xml.

COMMENT ON TABLE ops.sealed_secret IS 'S08, S09 and S26 are written by root only';
