const path = require('path');
const HtmlWebpackPlugin = require('html-webpack-plugin');
const MiniCssExtractPlugin = require('mini-css-extract-plugin');

module.exports = (env, argv) => {
  const isDev = argv.mode === 'development';
  return {
    entry: path.resolve(__dirname, 'frontend/src/index.js'),
    output: {
      path: path.resolve(__dirname, 'static'),
      filename: 'app.js',
      clean: false,
    },
    devtool: isDev ? 'source-map' : false,
    module: {
      rules: [
        {
          test: /\.css$/i,
          use: [MiniCssExtractPlugin.loader, 'css-loader'],
        },
      ],
    },
    plugins: [
      new MiniCssExtractPlugin({
        filename: 'style.css',
      }),
      new HtmlWebpackPlugin({
        template: path.resolve(__dirname, 'frontend/index.html'),
        filename: 'index.html',
        inject: false,
        minify: false,
      }),
    ],
    performance: {
      hints: false,
    },
  };
};
