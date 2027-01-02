class Libspiro < Formula
  desc "Library to simplify the drawing of curves"
  homepage "https://github.com/fontforge/libspiro"
  url "https://github.com/fontforge/libspiro/releases/download/20261231/libspiro-dist-20261231.tar.gz"
  sha256 "6e365b1e4114cd97ee476fccd99a0221c7ab17822d557aeb4331e2ee8f056fa0"
  license "GPL-3.0-or-later"
  version_scheme 1
  compatibility_version 1
  head "https://github.com/fontforge/libspiro.git", branch: "master"


  depends_on "italoag/intel/autoconf" => :build
  depends_on "italoag/intel/automake" => :build
  depends_on "italoag/intel/libtool" => :build

  # Fix inverted check using `sincos()` by default, which is missing on macOS 15
  patch do
    url "https://github.com/fontforge/libspiro/commit/a88a742e3f569c4e081635ada616e3ac4cba5333.patch?full_index=1"
    sha256 "85dd5aa254eb7d4bdb2a3629ef60dbb6a3183bc4203781c401bd67f0aa0c6786"
    type :unofficial
    resolves "https://github.com/fontforge/libspiro/pull/34"
  end

  deny_network_access!

  def install
    system "autoreconf", "--force", "--install", "--verbose"
    system "./configure", "--prefix=#{prefix}"
    system "make", "install"
  end

  test do
    (testpath/"test.c").write <<~C
      #include <spiroentrypoints.h>
      #include <bezctx.h>

      void moveto(bezctx *bc, double x, double y, int open) {}
      void lineto(bezctx *bc, double x, double y) {}
      void quadto(bezctx *bc, double x1, double y1, double x2, double y2) {}
      void curveto(bezctx *bc, double x1, double y1, double x2, double y2, double x3, double t3) {}
      void markknot(bezctx *bc, int knot) {}

      int main() {
        int done;
        bezctx bc = {moveto, lineto, quadto, curveto, markknot};
        spiro_cp path[] = {
          {-100, 0, SPIRO_G4}, {0, 100, SPIRO_G4},
          {100, 0, SPIRO_G4}, {0, -100, SPIRO_G4}
        };

        SpiroCPsToBezier1(path, sizeof(path)/sizeof(spiro_cp), 1, &bc, &done);
        return done == 0;
      }
    C
    system ENV.cc, "test.c", "-I#{include}", "-L#{lib}", "-lspiro", "-o", "test"
    system "./test"
  end
  bottle do
    root_url "https://github.com/italoag/homebrew-intel/releases/download/tahoe-bottles"
    sha256 cellar: :any, tahoe: "660907a9d00a61c8892db0b2129b7b4388d2dbfee8848d0960054b14401fca28"
  end

end
