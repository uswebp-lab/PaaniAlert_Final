@echo off
cd /d "%~dp0"
set /p GEMINI_API_KEY=Gemini API key (Enter to skip): 
set /p ADMIN_PIN=Staff code banayein: 
python -m pip install streamlit folium streamlit-folium streamlit-js-eval google-genai pillow pandas
python -m streamlit run paani_alert_max.py --server.port 8501
pause
