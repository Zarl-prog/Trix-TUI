class TrixIde < Formula
  include Language::Python::Virtualenv

  desc "A terminal-native IDE built with Textual"
  homepage "https://github.com/Zarl-prog/Trix-TUI"
  url "https://github.com/Zarl-prog/Trix-TUI/archive/refs/tags/v0.3.2.tar.gz"
  sha256 "a75754f6e002955e9cb864d79be6d0525ee52bc57ab5d37043c146384bea9a8d"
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
