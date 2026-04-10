from setuptools import setup, find_packages

setup(
    name="geonavigator",
    version="7.0.0",
    description="GeoNavigator - 地理科学数据智能下载助手 - 自愈SOP + 多模型支持",
    author="GeoNavigator",
    python_requires=">=3.9",
    packages=find_packages(),
    install_requires=[
        "openai>=1.0.0",
        "aiohttp>=3.9.0",
        "aiofiles>=23.0.0",
        "beautifulsoup4>=4.12.0",
        "python-dotenv>=1.0.0",
        "Pillow>=10.0.0",
    ],
    extras_require={
        "browser": ["playwright>=1.40.0"],
        "ui": ["gradio>=4.0.0"],
    },
    entry_points={
        "console_scripts": [
            "geonavigator=cli:main",
        ],
    },
)