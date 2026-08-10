class TrixIde < Formula
  include Language::Python::Virtualenv

  desc "A terminal-native IDE built with Textual"
  homepage "https://github.com/Zarl-prog/Trix-TUI"
  url "https://github.com/Zarl-prog/Trix-TUI/archive/refs/tags/v0.4.0.tar.gz"
  sha256 "007aea7536c0e68c00b2b2ddb75e8b4e8626b1a6122fe895fee3d8883bde7353"
  license "MIT"

  depends_on "python@3.14"

  def install
    venv = virtualenv_create(libexec, "python3")
    venv.pip_install_and_link buildpath
  end

  test do
    assert_match "trix", shell_output("#{bin}/trix --help", 1)
  end
end
