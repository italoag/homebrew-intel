class Yamllint < Formula
  include Language::Python::Virtualenv

  desc "Linter for YAML files"
  homepage "https://github.com/adrienverge/yamllint"
  url "https://files.pythonhosted.org/packages/28/a0/8fc2d68e132cf918f18273fdc8a1b8432b60d75ac12fdae4b0ef5c9d2e8d/yamllint-1.38.0.tar.gz"
  sha256 "09e5f29531daab93366bb061e76019d5e91691ef0a40328f04c927387d1d364d"
  license "GPL-3.0-or-later"
  compatibility_version 1
  head "https://github.com/adrienverge/yamllint.git", branch: "master"


  depends_on "italoag/intel/sphinx-doc" => :build
  depends_on "italoag/intel/libyaml"
  depends_on "italoag/intel/python@3.15"

  resource "pathspec" do
    url "https://files.pythonhosted.org/packages/5a/82/42f767fc1c1143d6fd36efb827202a2d997a375e160a71eb2888a925aac1/pathspec-1.1.1.tar.gz"
    sha256 "17db5ecd524104a120e173814c90367a96a98d07c45b2e10c2f3919fff91bf5a"
  end

  resource "pyyaml" do
    url "https://files.pythonhosted.org/packages/05/8e/961c0007c59b8dd7729d542c61a4d537767a59645b82a0b521206e1e25c2/pyyaml-6.0.3.tar.gz"
    sha256 "d76623373421df22fb4cf8817020cbb7ef15c725b9d5e45f17e189bfc384190f"
  end

  allow_network_access! :build

  def install
    virtualenv_install_with_resources

    # Use default theme instead of `sphinx_rtd_theme`.
    # Avoid adding `sphinx_rtd_theme` PyPI package as
    # we don't need HTML docs
    inreplace "docs/conf.py" do |s|
      s.gsub! "html_theme = 'sphinx_rtd_theme'", "html_theme = 'default'"
      s.gsub! "sphinx_rtd_theme", "sphinx.ext.autodoc"
    end

    system "make", "-C", "docs", "man", "SPHINXBUILD=#{formula_opt_bin("sphinx-doc")}/sphinx-build"
    man1.install "docs/_build/man/yamllint.1"
  end

  test do
    (testpath/"bad.yaml").write <<~YAML
      ---
      foo: bar: gee
    YAML
    output = shell_output("#{bin}/yamllint -f parsable -s bad.yaml", 1)
    assert_match "syntax error: mapping values are not allowed here", output

    (testpath/"good.yaml").write <<~YAML
      ---
      foo: bar
    YAML
    assert_empty shell_output("#{bin}/yamllint -f parsable -s good.yaml")
  end
  bottle do
    root_url "https://github.com/italoag/homebrew-intel/releases/download/tahoe-bottles"
    sha256 cellar: :any, tahoe: "bb5b96b283d663d08a5bbff9f7d62094202bd566bdce23904f544138b43e3716"
  end

end
